#include "../native_webview.h"

#include <WebView2.h>
#include <wrl.h>
#include <Shlwapi.h>
#include <wincodec.h>
#include <wincrypt.h>
#include <algorithm>
#include <cmath>
#include <cwctype>
#include <cwchar>
#include <memory>
#include <optional>
#include <string>
#include <utility>
#include <vector>

using Microsoft::WRL::Callback;
using Microsoft::WRL::ComPtr;

namespace {

class StaApartment {
public:
    StaApartment() : result_(CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED)) {}

    ~StaApartment() {
        if (initialized()) {
            CoUninitialize();
        }
    }

    StaApartment(const StaApartment &) = delete;
    StaApartment &operator=(const StaApartment &) = delete;

    bool initialized() const {
        return SUCCEEDED(result_);
    }

private:
    HRESULT result_;
};

enum class ScreencastState { stopped, starting, running, stopping };

struct Host {
    // Only the handle and active UI-thread calls own Host. Pending COM
    // callbacks hold weak references, so releasing them cannot uninitialize COM.
    StaApartment apartment;
    HWND parent = nullptr;
    HWND hwnd = nullptr;
    ComPtr<ICoreWebView2Controller> controller;
    std::optional<RECT> controller_bounds;
    ComPtr<ICoreWebView2> webview;
    ComPtr<ICoreWebView2_2> webview2;
    ComPtr<ICoreWebView2_4> webview4;
#if defined(__ICoreWebView2_21_INTERFACE_DEFINED__)
    ComPtr<ICoreWebView2_21> webview21;
#endif
    ComPtr<ICoreWebView2DevToolsProtocolEventReceiver> frame_stream_receiver;
    nwv_event_callback callback = nullptr;
    void *callback_user_data = nullptr;
    nwv_policy_callback policy_callback = nullptr;
    void *policy_user_data = nullptr;
    nwv_capture_callback capture_callback = nullptr;
    void *capture_user_data = nullptr;
    EventRegistrationToken navigation_starting_token {};
    EventRegistrationToken navigation_completed_token {};
    EventRegistrationToken title_changed_token {};
    EventRegistrationToken download_starting_token {};
    EventRegistrationToken new_window_requested_token {};
    EventRegistrationToken web_message_received_token {};
    EventRegistrationToken zoom_factor_changed_token {};
    EventRegistrationToken source_changed_token {};
    EventRegistrationToken history_changed_token {};
    EventRegistrationToken move_focus_requested_token {};
    EventRegistrationToken reload_token {};
    bool reload_shortcuts_enabled = false;
    EventRegistrationToken frame_stream_token {};
    std::wstring requested_screencast;
    uint64_t frame_stream_generation = 0;
    uint64_t screencast_command_id = 0;
    ScreencastState screencast_state = ScreencastState::stopped;
    // Pending until set. An empty result means ready, otherwise it holds the error.
    std::optional<std::wstring> initialization_result;
    bool visible = true;
    bool destroyed = false;
};

struct HostHandle {
    std::shared_ptr<Host> host;
};

const wchar_t *as_wide(const void *value) {
    return static_cast<const wchar_t *>(value);
}

const wchar_t *as_wide_or_empty(const void *value) {
    const wchar_t *text = as_wide(value);
    return text ? text : L"";
}

void emit_event(Host *host, int event_type, const wchar_t *message = L"") {
    if (host && !host->destroyed && host->callback) {
        host->callback(host->callback_user_data, event_type, message);
    }
}

void emit_initialization_result(Host *host) {
    if (!host->initialization_result || !host->callback || host->destroyed) {
        return;
    }
    const auto &message = *host->initialization_result;
    if (message.empty()) {
        emit_event(host, NWV_EVENT_READY);
        return;
    }

    const auto callback = host->callback;
    const auto user_data = host->callback_user_data;
    emit_event(host, NWV_EVENT_NAVIGATION_FAILED, message.c_str());
    if (host->callback == callback && host->callback_user_data == user_data) {
        emit_event(host, NWV_EVENT_INIT_FAILED, message.c_str());
    }
}

void complete_initialization(Host *host, const wchar_t *message = L"") {
    if (!host->destroyed && !host->initialization_result) {
        host->initialization_result.emplace(message);
        emit_initialization_result(host);
    }
}

void sync_visibility(Host *host) {
    if (host->controller) {
        host->controller->put_IsVisible(host->visible ? TRUE : FALSE);
    }
    if (!host->destroyed && host->hwnd) {
        ShowWindow(host->hwnd, host->visible ? SW_SHOWNA : SW_HIDE);
    }
}

void emit_zoom_factor_changed(Host *host, double factor) {
    wchar_t message[32] {};
    swprintf_s(message, L"%.6f", factor);
    emit_event(host, NWV_EVENT_ZOOM_FACTOR_CHANGED, message);
}

bool ask_policy(Host *host, int event_type, const wchar_t *message = L"") {
    if (!host || host->destroyed || !host->policy_callback) {
        return false;
    }
    return host->policy_callback(host->policy_user_data, event_type, message) != 0;
}

void emit_capture(
    Host *host,
    int request_id,
    bool success,
    const std::vector<uint8_t> &data,
    const wchar_t *error_message = L""
) {
    if (!host || host->destroyed || !host->capture_callback) {
        return;
    }

    host->capture_callback(
        host->capture_user_data,
        request_id,
        success ? 1 : 0,
        data.empty() ? nullptr : data.data(),
        data.size(),
        error_message
    );
}

void sync_bounds_to_parent(Host *host) {
    if (!host || host->destroyed || !host->parent || !host->hwnd) {
        return;
    }

    RECT parent_rect {};
    RECT host_rect {};
    if (!GetClientRect(host->parent, &parent_rect) || !GetClientRect(host->hwnd, &host_rect)) {
        return;
    }

    // QWidget geometry is expressed in device-independent pixels. The native
    // parent client rect is the authoritative raw-pixel size for both the
    // child HWND and WebView2, including per-monitor DPI transitions.
    if (!EqualRect(&parent_rect, &host_rect)) {
        if (!SetWindowPos(
            host->hwnd,
            nullptr,
            0,
            0,
            parent_rect.right - parent_rect.left,
            parent_rect.bottom - parent_rect.top,
            SWP_NOZORDER | SWP_NOACTIVATE
        ) || host->destroyed || !GetClientRect(host->hwnd, &host_rect)) {
            return;
        }
    }

    auto controller = host->controller;
    if (controller && (!host->controller_bounds || !EqualRect(&*host->controller_bounds, &host_rect))
        && SUCCEEDED(controller->put_Bounds(host_rect))) {
        host->controller_bounds = host_rect;
    }
}

bool stream_to_bytes(IStream *stream, std::vector<uint8_t> &out) {
    if (!stream) {
        return false;
    }

    STATSTG stat {};
    if (FAILED(stream->Stat(&stat, STATFLAG_NONAME))) {
        return false;
    }

    ULARGE_INTEGER size = stat.cbSize;
    if (size.HighPart != 0) {
        return false;
    }

    LARGE_INTEGER start {};
    if (FAILED(stream->Seek(start, STREAM_SEEK_SET, nullptr))) {
        return false;
    }

    out.assign(static_cast<size_t>(size.LowPart), 0);
    if (out.empty()) {
        return true;
    }

    ULONG read = 0;
    return SUCCEEDED(stream->Read(out.data(), static_cast<ULONG>(out.size()), &read))
        && read == out.size();
}

std::wstring json_string_value(const std::wstring &json, const wchar_t *key) {
    std::wstring marker = L"\"";
    marker += key;
    marker += L"\":\"";
    size_t pos = json.find(marker);
    if (pos == std::wstring::npos) {
        return L"";
    }
    pos += marker.size();
    std::wstring value;
    value.reserve(4096);
    bool escaped = false;
    for (; pos < json.size(); ++pos) {
        const wchar_t ch = json[pos];
        if (escaped) {
            value.push_back(ch);
            escaped = false;
            continue;
        }
        if (ch == L'\\') {
            escaped = true;
            continue;
        }
        if (ch == L'"') {
            break;
        }
        value.push_back(ch);
    }
    return value;
}

int json_int_value(const std::wstring &json, const wchar_t *key, int fallback = -1) {
    std::wstring marker = L"\"";
    marker += key;
    marker += L"\":";
    size_t pos = json.find(marker);
    if (pos == std::wstring::npos) {
        return fallback;
    }
    pos += marker.size();
    while (pos < json.size() && iswspace(json[pos])) {
        ++pos;
    }
    bool negative = false;
    if (pos < json.size() && json[pos] == L'-') {
        negative = true;
        ++pos;
    }
    int value = 0;
    bool has_digit = false;
    while (pos < json.size() && iswdigit(json[pos])) {
        has_digit = true;
        value = value * 10 + static_cast<int>(json[pos] - L'0');
        ++pos;
    }
    if (!has_digit) {
        return fallback;
    }
    return negative ? -value : value;
}

bool base64_decode(const std::wstring &encoded, std::vector<uint8_t> &out) {
    DWORD size = 0;
    if (!CryptStringToBinaryW(
            encoded.c_str(),
            0,
            CRYPT_STRING_BASE64,
            nullptr,
            &size,
            nullptr,
            nullptr
        ) || size == 0) {
        return false;
    }

    out.assign(size, 0);
    if (!CryptStringToBinaryW(
            encoded.c_str(),
            0,
            CRYPT_STRING_BASE64,
            out.data(),
            &size,
            nullptr,
            nullptr
        )) {
        out.clear();
        return false;
    }
    out.resize(size);
    return true;
}

std::wstring make_screencast_params(int quality, int max_width, int max_height, int every_nth_frame) {
    quality = std::max(1, std::min(100, quality));
    every_nth_frame = std::max(1, every_nth_frame);

    std::wstring params = L"{\"format\":\"jpeg\",\"quality\":";
    params += std::to_wstring(quality);
    params += L",\"everyNthFrame\":";
    params += std::to_wstring(every_nth_frame);
    if (max_width > 0) {
        params += L",\"maxWidth\":";
        params += std::to_wstring(max_width);
    }
    if (max_height > 0) {
        params += L",\"maxHeight\":";
        params += std::to_wstring(max_height);
    }
    params += L"}";
    return params;
}

bool is_current_frame_stream(const Host *host, uint64_t generation) {
    return host && !host->destroyed && host->frame_stream_receiver
        && host->frame_stream_generation == generation;
}

void acknowledge_screencast_frame(Host *host, uint64_t generation, int session_id) {
    if (!is_current_frame_stream(host, generation) || !host->webview || session_id < 0) {
        return;
    }
    std::wstring params = L"{\"sessionId\":";
    params += std::to_wstring(session_id);
    params += L"}";
    host->webview->CallDevToolsProtocolMethod(L"Page.screencastFrameAck", params.c_str(), nullptr);
}

void detach_frame_stream_receiver(Host *host) {
    auto receiver = std::move(host->frame_stream_receiver);
    const auto token = std::exchange(host->frame_stream_token, EventRegistrationToken {});
    if (receiver) {
        receiver->remove_DevToolsProtocolEventReceived(token);
    }
}

void clear_frame_stream_request(Host *host) {
    if (!host->requested_screencast.empty()) {
        host->requested_screencast.clear();
        ++host->frame_stream_generation;
    }
    detach_frame_stream_receiver(host);
}

bool attach_frame_stream_receiver(const std::shared_ptr<Host> &host, uint64_t generation) {
    auto webview = host->webview;
    ComPtr<ICoreWebView2DevToolsProtocolEventReceiver> receiver;
    HRESULT hr = webview->GetDevToolsProtocolEventReceiver(L"Page.screencastFrame", &receiver);
    if (FAILED(hr) || !receiver) {
        return false;
    }

    EventRegistrationToken token {};
    hr = receiver->add_DevToolsProtocolEventReceived(
        Callback<ICoreWebView2DevToolsProtocolEventReceivedEventHandler>(
            [weak_host = std::weak_ptr<Host>(host), generation](
                ICoreWebView2 *, ICoreWebView2DevToolsProtocolEventReceivedEventArgs *args
            ) -> HRESULT {
                auto host = weak_host.lock();
                if (!args || !is_current_frame_stream(host.get(), generation)) {
                    return S_OK;
                }

                LPWSTR json = nullptr;
                if (FAILED(args->get_ParameterObjectAsJson(&json)) || !json) {
                    return S_OK;
                }

                std::wstring payload = json;
                CoTaskMemFree(json);

                const int session_id = json_int_value(payload, L"sessionId", -1);
                acknowledge_screencast_frame(host.get(), generation, session_id);
                if (!is_current_frame_stream(host.get(), generation)) {
                    return S_OK;
                }

                const std::wstring data64 = json_string_value(payload, L"data");
                if (data64.empty()) {
                    return S_OK;
                }

                std::vector<uint8_t> jpeg;
                if (!base64_decode(data64, jpeg) || jpeg.empty()) {
                    emit_capture(host.get(), 0, false, {}, L"Failed to decode screencast frame.");
                    return S_OK;
                }

                emit_capture(host.get(), 0, true, jpeg);
                return S_OK;
            }
        ).Get(),
        &token
    );
    if (FAILED(hr)) {
        return false;
    }
    if (host->destroyed || host->frame_stream_generation != generation) {
        receiver->remove_DevToolsProtocolEventReceived(token);
        return false;
    }

    host->frame_stream_receiver = std::move(receiver);
    host->frame_stream_token = token;
    return true;
}

void fail_frame_stream(Host *host, const wchar_t *message) {
    clear_frame_stream_request(host);
    if (message) {
        emit_capture(host, 0, false, {}, message);
    }
}

bool update_frame_stream(const std::shared_ptr<Host> &host, bool report_start_failure);

bool is_current_screencast_command(const Host *host, uint64_t id, ScreencastState state) {
    return host && !host->destroyed && host->screencast_command_id == id
        && host->screencast_state == state;
}

bool start_screencast(const std::shared_ptr<Host> &host, bool report_failure) {
    static constexpr wchar_t error[] = L"Failed to start the WebView2 screencast.";
    const auto generation = host->frame_stream_generation;
    const auto command_id = ++host->screencast_command_id;
    const auto params = host->requested_screencast;
    auto webview = host->webview;
    host->screencast_state = ScreencastState::starting;
    if (attach_frame_stream_receiver(host, generation)) {
        const HRESULT hr = webview->CallDevToolsProtocolMethod(
            L"Page.startScreencast",
            params.c_str(),
            Callback<ICoreWebView2CallDevToolsProtocolMethodCompletedHandler>(
                [weak_host = std::weak_ptr<Host>(host), generation, command_id](
                    HRESULT status, LPCWSTR
                ) -> HRESULT {
                    auto host = weak_host.lock();
                    if (!is_current_screencast_command(host.get(), command_id, ScreencastState::starting)) {
                        return S_OK;
                    }
                    // After dispatch, a failed reply also requires a stop before retrying.
                    host->screencast_state = ScreencastState::running;
                    if (FAILED(status) && host->frame_stream_generation == generation) {
                        fail_frame_stream(host.get(), error);
                    }
                    update_frame_stream(host, true);
                    return S_OK;
                }
            ).Get()
        );
        if (SUCCEEDED(hr)) {
            return true;
        }
    }

    if (!is_current_screencast_command(host.get(), command_id, ScreencastState::starting)) {
        return false;
    }
    host->screencast_state = ScreencastState::stopped;
    if (host->frame_stream_generation != generation) {
        return update_frame_stream(host, true);
    }
    fail_frame_stream(host.get(), report_failure ? error : nullptr);
    return false;
}

void complete_screencast_stop(const std::shared_ptr<Host> &host, uint64_t command_id, HRESULT status) {
    if (!is_current_screencast_command(host.get(), command_id, ScreencastState::stopping)) {
        return;
    }
    if (FAILED(status)) {
        // The browser may still be streaming. Require another stop on retry.
        host->screencast_state = ScreencastState::running;
        fail_frame_stream(host.get(), L"Failed to stop the WebView2 screencast.");
        return;
    }
    host->screencast_state = ScreencastState::stopped;
    update_frame_stream(host, true);
}

void stop_screencast(const std::shared_ptr<Host> &host) {
    auto webview = host->webview;
    const auto command_id = ++host->screencast_command_id;
    host->screencast_state = ScreencastState::stopping;
    const HRESULT hr = webview->CallDevToolsProtocolMethod(
        L"Page.stopScreencast",
        L"{}",
        Callback<ICoreWebView2CallDevToolsProtocolMethodCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host), command_id](HRESULT status, LPCWSTR) -> HRESULT {
                if (auto host = weak_host.lock()) {
                    complete_screencast_stop(host, command_id, status);
                }
                return S_OK;
            }
        ).Get()
    );
    if (FAILED(hr)) {
        complete_screencast_stop(host, command_id, hr);
    }
}

bool update_frame_stream(const std::shared_ptr<Host> &host, bool report_start_failure) {
    if (host->destroyed || !host->webview) {
        return false;
    }
    // WebView2 dispatches CDP calls in order, but can process them out of
    // order. Run at most one start/stop command and reconcile on completion.
    switch (host->screencast_state) {
    case ScreencastState::stopped:
        return host->requested_screencast.empty() || start_screencast(host, report_start_failure);
    case ScreencastState::running:
        if (!host->frame_stream_receiver) {
            stop_screencast(host);
        }
        break;
    case ScreencastState::starting:
    case ScreencastState::stopping:
        break;
    }
    return true;
}

bool encode_crop_png(
    const std::vector<uint8_t> &input,
    int x,
    int y,
    int width,
    int height,
    std::vector<uint8_t> &output,
    std::wstring &error
) {
    if (width <= 0 || height <= 0) {
        output = input;
        return true;
    }

    ComPtr<IStream> input_stream;
    input_stream.Attach(SHCreateMemStream(input.data(), static_cast<UINT>(input.size())));
    if (!input_stream) {
        error = L"Failed to create capture input stream.";
        return false;
    }

    ComPtr<IWICImagingFactory> factory;
    HRESULT hr = CoCreateInstance(
        CLSID_WICImagingFactory,
        nullptr,
        CLSCTX_INPROC_SERVER,
        IID_PPV_ARGS(&factory)
    );
    if (FAILED(hr) || !factory) {
        error = L"Failed to create WIC imaging factory.";
        return false;
    }

    ComPtr<IWICBitmapDecoder> decoder;
    hr = factory->CreateDecoderFromStream(
        input_stream.Get(),
        nullptr,
        WICDecodeMetadataCacheOnLoad,
        &decoder
    );
    if (FAILED(hr) || !decoder) {
        error = L"Failed to decode captured PNG.";
        return false;
    }

    ComPtr<IWICBitmapFrameDecode> frame;
    hr = decoder->GetFrame(0, &frame);
    if (FAILED(hr) || !frame) {
        error = L"Failed to read captured PNG frame.";
        return false;
    }

    UINT image_width = 0;
    UINT image_height = 0;
    frame->GetSize(&image_width, &image_height);
    if (image_width == 0 || image_height == 0) {
        error = L"Captured PNG has an empty size.";
        return false;
    }

    const int left = std::max(0, x);
    const int top = std::max(0, y);
    if (left >= static_cast<int>(image_width) || top >= static_cast<int>(image_height)) {
        error = L"Capture region is outside the webview bounds.";
        return false;
    }

    const int crop_width = std::min(width, static_cast<int>(image_width) - left);
    const int crop_height = std::min(height, static_cast<int>(image_height) - top);
    if (crop_width <= 0 || crop_height <= 0) {
        error = L"Capture region is empty.";
        return false;
    }

    if (left == 0 && top == 0
        && crop_width == static_cast<int>(image_width)
        && crop_height == static_cast<int>(image_height)) {
        output = input;
        return true;
    }

    WICRect rect { left, top, crop_width, crop_height };
    ComPtr<IWICBitmapClipper> clipper;
    hr = factory->CreateBitmapClipper(&clipper);
    if (FAILED(hr) || !clipper || FAILED(clipper->Initialize(frame.Get(), &rect))) {
        error = L"Failed to crop captured PNG.";
        return false;
    }

    ComPtr<IWICFormatConverter> converter;
    hr = factory->CreateFormatConverter(&converter);
    if (FAILED(hr) || !converter) {
        error = L"Failed to create WIC format converter.";
        return false;
    }

    hr = converter->Initialize(
        clipper.Get(),
        GUID_WICPixelFormat32bppBGRA,
        WICBitmapDitherTypeNone,
        nullptr,
        0.0,
        WICBitmapPaletteTypeCustom
    );
    if (FAILED(hr)) {
        error = L"Failed to convert cropped image.";
        return false;
    }

    ComPtr<IStream> output_stream;
    output_stream.Attach(SHCreateMemStream(nullptr, 0));
    if (!output_stream) {
        error = L"Failed to create capture output stream.";
        return false;
    }

    ComPtr<IWICBitmapEncoder> encoder;
    hr = factory->CreateEncoder(GUID_ContainerFormatPng, nullptr, &encoder);
    if (FAILED(hr) || !encoder || FAILED(encoder->Initialize(output_stream.Get(), WICBitmapEncoderNoCache))) {
        error = L"Failed to initialize PNG encoder.";
        return false;
    }

    ComPtr<IWICBitmapFrameEncode> encoded_frame;
    hr = encoder->CreateNewFrame(&encoded_frame, nullptr);
    if (FAILED(hr) || !encoded_frame || FAILED(encoded_frame->Initialize(nullptr))) {
        error = L"Failed to create encoded PNG frame.";
        return false;
    }

    WICPixelFormatGUID pixel_format = GUID_WICPixelFormat32bppBGRA;
    hr = encoded_frame->SetSize(static_cast<UINT>(crop_width), static_cast<UINT>(crop_height));
    if (FAILED(hr) || FAILED(encoded_frame->SetPixelFormat(&pixel_format))) {
        error = L"Failed to configure encoded PNG frame.";
        return false;
    }

    hr = encoded_frame->WriteSource(converter.Get(), nullptr);
    if (FAILED(hr) || FAILED(encoded_frame->Commit()) || FAILED(encoder->Commit())) {
        error = L"Failed to encode cropped PNG.";
        return false;
    }

    if (!stream_to_bytes(output_stream.Get(), output)) {
        error = L"Failed to read cropped PNG bytes.";
        return false;
    }
    return true;
}

bool attach_reload_shortcuts(const std::shared_ptr<Host> &host) {
    return SUCCEEDED(host->controller->add_AcceleratorKeyPressed(
        Callback<ICoreWebView2AcceleratorKeyPressedEventHandler>(
            [weak_host = std::weak_ptr<Host>(host)](
                ICoreWebView2Controller *, ICoreWebView2AcceleratorKeyPressedEventArgs *args
            ) -> HRESULT {
                auto host = weak_host.lock();
                UINT key = 0;
                COREWEBVIEW2_KEY_EVENT_KIND kind {};
                COREWEBVIEW2_PHYSICAL_KEY_STATUS status {};
                if (!host || host->destroyed || !host->reload_shortcuts_enabled || !host->callback
                    || !args || FAILED(args->get_VirtualKey(&key)) || key != VK_F5
                    || FAILED(args->get_KeyEventKind(&kind)) || kind != COREWEBVIEW2_KEY_EVENT_KIND_KEY_DOWN
                    || FAILED(args->get_PhysicalKeyStatus(&status)) || status.IsMenuKeyDown
                    || ((GetKeyState(VK_SHIFT) | GetKeyState(VK_LWIN) | GetKeyState(VK_RWIN)) & 0x8000)) {
                    return S_OK;
                }
                const bool control = (GetKeyState(VK_CONTROL) & 0x8000) != 0;
                if (SUCCEEDED(args->put_Handled(TRUE)) && !status.WasKeyDown) {
                    emit_event(host.get(), NWV_EVENT_RELOAD_REQUESTED, control ? L"clear-site" : L"reload");
                }
                return S_OK;
            }
        ).Get(),
        &host->reload_token
    ));
}

void attach_events(const std::shared_ptr<Host> &host) {
    const std::weak_ptr<Host> weak_host = host;
    host->controller->add_MoveFocusRequested(
        Callback<ICoreWebView2MoveFocusRequestedEventHandler>(
            [weak_host](ICoreWebView2Controller *, ICoreWebView2MoveFocusRequestedEventArgs *args) -> HRESULT {
                auto host = weak_host.lock();
                COREWEBVIEW2_MOVE_FOCUS_REASON reason {};
                if (!host || host->destroyed || !args || FAILED(args->get_Reason(&reason))) {
                    return S_OK;
                }
                // Qt Quick resolves traversal after this handler returns. Keep WebView2's
                // native fallback available when the callback cannot transfer focus.
                if (reason == COREWEBVIEW2_MOVE_FOCUS_REASON_NEXT) {
                    emit_event(host.get(), NWV_EVENT_MOVE_FOCUS_REQUESTED, L"next");
                } else if (reason == COREWEBVIEW2_MOVE_FOCUS_REASON_PREVIOUS) {
                    emit_event(host.get(), NWV_EVENT_MOVE_FOCUS_REQUESTED, L"previous");
                }
                return S_OK;
            }
        ).Get(),
        &host->move_focus_requested_token
    );

    host->webview->add_SourceChanged(
        Callback<ICoreWebView2SourceChangedEventHandler>(
            [weak_host](ICoreWebView2 *sender, ICoreWebView2SourceChangedEventArgs *) -> HRESULT {
                auto host = weak_host.lock();
                LPWSTR uri = nullptr;
                if (host && !host->destroyed && SUCCEEDED(sender->get_Source(&uri)) && uri) {
                    emit_event(host.get(), NWV_EVENT_URL_CHANGED, uri);
                    CoTaskMemFree(uri);
                }
                return S_OK;
            }
        ).Get(),
        &host->source_changed_token
    );

    host->webview->add_HistoryChanged(
        Callback<ICoreWebView2HistoryChangedEventHandler>(
            [weak_host](ICoreWebView2 *, IUnknown *) -> HRESULT {
                auto host = weak_host.lock();
                emit_event(host.get(), NWV_EVENT_HISTORY_CHANGED);
                return S_OK;
            }
        ).Get(),
        &host->history_changed_token
    );

    host->controller->add_ZoomFactorChanged(
        Callback<ICoreWebView2ZoomFactorChangedEventHandler>(
            [weak_host](ICoreWebView2Controller *sender, IUnknown *) -> HRESULT {
                auto host = weak_host.lock();
                double factor = 1.0;
                if (host && !host->destroyed && SUCCEEDED(sender->get_ZoomFactor(&factor))) {
                    emit_zoom_factor_changed(host.get(), factor);
                }
                return S_OK;
            }
        ).Get(),
        &host->zoom_factor_changed_token
    );

    host->webview->add_NavigationStarting(
        Callback<ICoreWebView2NavigationStartingEventHandler>(
            [weak_host](ICoreWebView2 *, ICoreWebView2NavigationStartingEventArgs *args) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                LPWSTR uri = nullptr;
                if (SUCCEEDED(args->get_Uri(&uri)) && uri) {
                    emit_event(host.get(), NWV_EVENT_NAVIGATION_STARTED, uri);
                    CoTaskMemFree(uri);
                } else {
                    emit_event(host.get(), NWV_EVENT_NAVIGATION_STARTED);
                }
                return S_OK;
            }
        ).Get(),
        &host->navigation_starting_token
    );

    host->webview->add_NavigationCompleted(
        Callback<ICoreWebView2NavigationCompletedEventHandler>(
            [weak_host](ICoreWebView2 *, ICoreWebView2NavigationCompletedEventArgs *args) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                BOOL success = FALSE;
                args->get_IsSuccess(&success);
                emit_event(
                    host.get(),
                    success ? NWV_EVENT_NAVIGATION_FINISHED : NWV_EVENT_NAVIGATION_FAILED
                );
                return S_OK;
            }
        ).Get(),
        &host->navigation_completed_token
    );

    host->webview->add_DocumentTitleChanged(
        Callback<ICoreWebView2DocumentTitleChangedEventHandler>(
            [weak_host](ICoreWebView2 *sender, IUnknown *) -> HRESULT {
                auto host = weak_host.lock();
                LPWSTR title = nullptr;
                if (host && !host->destroyed && SUCCEEDED(sender->get_DocumentTitle(&title)) && title) {
                    emit_event(host.get(), NWV_EVENT_TITLE_CHANGED, title);
                    CoTaskMemFree(title);
                }
                return S_OK;
            }
        ).Get(),
        &host->title_changed_token
    );

    if (SUCCEEDED(host->webview.As(&host->webview4)) && host->webview4) {
        host->webview4->add_DownloadStarting(
            Callback<ICoreWebView2DownloadStartingEventHandler>(
                [weak_host](ICoreWebView2 *, ICoreWebView2DownloadStartingEventArgs *args) -> HRESULT {
                    auto host = weak_host.lock();
                    if (!host || host->destroyed) {
                        return S_OK;
                    }
                    ComPtr<ICoreWebView2DownloadOperation> operation;
                    std::wstring uri;

                    if (SUCCEEDED(args->get_DownloadOperation(&operation)) && operation) {
                        LPWSTR raw_uri = nullptr;
                        if (SUCCEEDED(operation->get_Uri(&raw_uri)) && raw_uri) {
                            uri = raw_uri;
                            CoTaskMemFree(raw_uri);
                        }
                    }

                    emit_event(host.get(), NWV_EVENT_DOWNLOAD_REQUESTED, uri.c_str());

                    const bool allowed = ask_policy(
                        host.get(),
                        NWV_EVENT_DOWNLOAD_REQUESTED,
                        uri.c_str()
                    );
                    args->put_Cancel(allowed ? FALSE : TRUE);
                    args->put_Handled(TRUE);
                    return S_OK;
                }
            ).Get(),
            &host->download_starting_token
        );
    }

    host->webview->add_NewWindowRequested(
        Callback<ICoreWebView2NewWindowRequestedEventHandler>(
            [weak_host](ICoreWebView2 *, ICoreWebView2NewWindowRequestedEventArgs *args) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                LPWSTR uri = nullptr;
                if (SUCCEEDED(args->get_Uri(&uri)) && uri) {
                    emit_event(host.get(), NWV_EVENT_NEW_WINDOW_REQUESTED, uri);
                    CoTaskMemFree(uri);
                } else {
                    emit_event(host.get(), NWV_EVENT_NEW_WINDOW_REQUESTED);
                }

                args->put_Handled(TRUE);
                return S_OK;
            }
        ).Get(),
        &host->new_window_requested_token
    );

    host->webview->add_WebMessageReceived(
        Callback<ICoreWebView2WebMessageReceivedEventHandler>(
            [weak_host](ICoreWebView2 *, ICoreWebView2WebMessageReceivedEventArgs *args) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                LPWSTR message = nullptr;
                if (SUCCEEDED(args->TryGetWebMessageAsString(&message)) && message) {
                    emit_event(host.get(), NWV_EVENT_SCRIPT_MESSAGE, message);
                    CoTaskMemFree(message);
                    return S_OK;
                }

                if (SUCCEEDED(args->get_WebMessageAsJson(&message)) && message) {
                    emit_event(host.get(), NWV_EVENT_SCRIPT_MESSAGE, message);
                    CoTaskMemFree(message);
                }
                return S_OK;
            }
        ).Get(),
        &host->web_message_received_token
    );
}

void complete_site_cookies(Host *host, int request_id, bool success) {
    emit_event(host, success ? NWV_EVENT_SITE_COOKIES_CLEARED : NWV_EVENT_SITE_COOKIES_FAILED,
               std::to_wstring(request_id).c_str());
}

bool verify_site_cookies(
    const std::shared_ptr<Host> &host, const std::wstring &url, int request_id, bool allow_recheck
) {
    ComPtr<ICoreWebView2CookieManager> manager;
    if (FAILED(host->webview2->get_CookieManager(&manager)) || !manager) {
        return false;
    }
    return SUCCEEDED(manager->GetCookies(
        url.c_str(),
        Callback<ICoreWebView2GetCookiesCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host), url, request_id, allow_recheck](
                HRESULT status, ICoreWebView2CookieList *remaining
            ) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                UINT count = 0;
                const bool valid = SUCCEEDED(status) && remaining && SUCCEEDED(remaining->get_Count(&count));
                // DeleteCookie may still be resolving its targets during the first
                // read. Cross one more cookie-manager round trip without deleting
                // again, so cookies created in the meantime are never targeted.
                if (valid && count && allow_recheck && verify_site_cookies(host, url, request_id, false)) {
                    return S_OK;
                }
                complete_site_cookies(host.get(), request_id, valid && count == 0);
                return S_OK;
            }
        ).Get()
    ));
}

bool delete_site_cookies(
    const std::shared_ptr<Host> &host, const std::wstring &url, int request_id,
    ICoreWebView2CookieList *cookies, UINT count
) {
    ComPtr<ICoreWebView2CookieManager> manager;
    if (FAILED(host->webview2->get_CookieManager(&manager)) || !manager) {
        return false;
    }
    bool success = true;
    for (UINT i = 0; i < count; ++i) {
        ComPtr<ICoreWebView2Cookie> cookie;
        if (FAILED(cookies->GetValueAtIndex(i, &cookie)) || !cookie
            || FAILED(manager->DeleteCookie(cookie.Get()))) {
            success = false;
        }
    }

    return success && verify_site_cookies(host, url, request_id, true);
}

} // namespace

extern "C" {

NWV_EXPORT void *nwv_create(void *parent_view, const nwv_options *options) {
    auto host = std::make_shared<Host>();
    if (!host->apartment.initialized()) {
        return nullptr;
    }
    host->parent = static_cast<HWND>(parent_view);

    host->hwnd = CreateWindowExW(
        0,
        L"STATIC",
        L"",
        WS_CHILD | WS_VISIBLE | WS_CLIPSIBLINGS | WS_CLIPCHILDREN,
        0,
        0,
        1,
        1,
        host->parent,
        nullptr,
        GetModuleHandleW(nullptr),
        nullptr
    );

    if (!host->hwnd) {
        return nullptr;
    }

    const wchar_t *runtime_path = options ? as_wide(options->runtime_path) : nullptr;
    const wchar_t *user_data_folder = options ? as_wide(options->user_data_folder) : nullptr;

    HRESULT hr = CreateCoreWebView2EnvironmentWithOptions(
        runtime_path,
        user_data_folder,
        nullptr,
        Callback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host)](
                HRESULT result, ICoreWebView2Environment *environment
            ) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                if (FAILED(result) || !environment) {
                    complete_initialization(host.get(), L"Failed to create WebView2 environment");
                    return result;
                }

                HRESULT start_result = environment->CreateCoreWebView2Controller(
                    host->hwnd,
                    Callback<ICoreWebView2CreateCoreWebView2ControllerCompletedHandler>(
                        [weak_host](HRESULT controller_result, ICoreWebView2Controller *controller) -> HRESULT {
                            auto host = weak_host.lock();
                            if (!host || host->destroyed) {
                                if (controller) {
                                    controller->Close();
                                }
                                return S_OK;
                            }
                            if (FAILED(controller_result) || !controller) {
                                if (controller) {
                                    controller->Close();
                                }
                                complete_initialization(host.get(), L"Failed to create WebView2 controller");
                                return controller_result;
                            }

                            ComPtr<ICoreWebView2> webview;
                            const HRESULT webview_result = controller->get_CoreWebView2(&webview);
                            if (FAILED(webview_result) || !webview) {
                                controller->Close();
                                complete_initialization(host.get(), L"Failed to obtain WebView2 from its controller");
                                return FAILED(webview_result) ? webview_result : E_FAIL;
                            }
                            host->controller = controller;
                            host->webview = std::move(webview);
                            host->webview.As(&host->webview2);
#if defined(__ICoreWebView2_21_INTERFACE_DEFINED__)
                            host->webview.As(&host->webview21);
#endif
                            attach_events(host);
                            sync_bounds_to_parent(host.get());
                            if (!host->visible && !host->destroyed) {
                                sync_visibility(host.get());
                            }

                            complete_initialization(host.get());
                            return S_OK;
                        }
                    ).Get()
                );
                if (FAILED(start_result) && !host->destroyed) {
                    complete_initialization(host.get(), L"Failed to start creating the WebView2 controller");
                    return start_result;
                }
                return S_OK;
            }
        ).Get()
    );

    if (FAILED(hr)) {
        DestroyWindow(host->hwnd);
        return nullptr;
    }

    sync_bounds_to_parent(host.get());
    return new HostHandle { host };
}

NWV_EXPORT uintptr_t nwv_get_native_view(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    return host_handle && host_handle->host && !host_handle->host->destroyed
        ? reinterpret_cast<uintptr_t>(host_handle->host->hwnd)
        : 0;
}

NWV_EXPORT void nwv_destroy(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;

    if (host->destroyed) {
        return;
    }
    host->destroyed = true;
    host->callback = nullptr;
    host->policy_callback = nullptr;
    host->capture_callback = nullptr;
    clear_frame_stream_request(host.get());
    if (host->webview) {
        host->webview->remove_SourceChanged(host->source_changed_token);
        host->webview->remove_HistoryChanged(host->history_changed_token);
        host->webview->remove_NavigationStarting(host->navigation_starting_token);
        host->webview->remove_NavigationCompleted(host->navigation_completed_token);
        host->webview->remove_DocumentTitleChanged(host->title_changed_token);
        if (host->webview4) {
            host->webview4->remove_DownloadStarting(host->download_starting_token);
        }
        host->webview->remove_NewWindowRequested(host->new_window_requested_token);
        host->webview->remove_WebMessageReceived(host->web_message_received_token);
    }

    if (host->controller) {
        if (host->reload_shortcuts_enabled) {
            host->controller->remove_AcceleratorKeyPressed(host->reload_token);
        }
        host->controller->remove_MoveFocusRequested(host->move_focus_requested_token);
        host->controller->remove_ZoomFactorChanged(host->zoom_factor_changed_token);
        host->controller->Close();
        host->controller.Reset();
    }

    host->webview.Reset();
    host->webview2.Reset();
    host->webview4.Reset();
#if defined(__ICoreWebView2_21_INTERFACE_DEFINED__)
    host->webview21.Reset();
#endif

    if (host->hwnd) {
        DestroyWindow(host->hwnd);
        host->hwnd = nullptr;
    }

    delete host_handle;
}

NWV_EXPORT void nwv_set_event_callback(void *handle, nwv_event_callback callback, void *user_data) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;
    if (host->destroyed || (host->callback == callback && host->callback_user_data == user_data)) {
        return;
    }

    host->callback = callback;
    host->callback_user_data = user_data;
    emit_initialization_result(host.get());
}

NWV_EXPORT void nwv_set_policy_callback(void *handle, nwv_policy_callback callback, void *user_data) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;

    host->policy_callback = callback;
    host->policy_user_data = user_data;
}

NWV_EXPORT void nwv_set_capture_callback(void *handle, nwv_capture_callback callback, void *user_data) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;

    host->capture_callback = callback;
    host->capture_user_data = user_data;
}

NWV_EXPORT void nwv_resize(void *handle, int, int) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;
    if (host->destroyed || !host->hwnd) {
        return;
    }

    sync_bounds_to_parent(host.get());
}

NWV_EXPORT int nwv_navigate(void *handle, const void *url) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview || !url) {
        return 0;
    }
    return SUCCEEDED(host_handle->host->webview->Navigate(as_wide(url))) ? 1 : 0;
}

NWV_EXPORT int nwv_set_html(void *handle, const void *html, const void *) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview || !html) {
        return 0;
    }
    return SUCCEEDED(host_handle->host->webview->NavigateToString(as_wide(html))) ? 1 : 0;
}

NWV_EXPORT int nwv_set_reload_shortcuts_enabled(void *handle, int enabled) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->controller) {
        return 0;
    }
    auto host = host_handle->host;
    if (host->reload_shortcuts_enabled != (enabled != 0)) {
        const bool changed = enabled ? attach_reload_shortcuts(host)
                                     : SUCCEEDED(host->controller->remove_AcceleratorKeyPressed(host->reload_token));
        if (!changed) {
            return 0;
        }
    }
    host->reload_shortcuts_enabled = enabled != 0;
    return 1;
}

NWV_EXPORT int nwv_reload(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    return host_handle && !host_handle->host->destroyed && host_handle->host->webview
        && SUCCEEDED(host_handle->host->webview->Reload()) ? 1 : 0;
}

NWV_EXPORT int nwv_go_back(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    return host_handle && !host_handle->host->destroyed && host_handle->host->webview
        && SUCCEEDED(host_handle->host->webview->GoBack()) ? 1 : 0;
}

NWV_EXPORT int nwv_go_forward(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    return host_handle && !host_handle->host->destroyed && host_handle->host->webview
        && SUCCEEDED(host_handle->host->webview->GoForward()) ? 1 : 0;
}

NWV_EXPORT int nwv_eval_js(void *handle, const void *script) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview || !script) {
        return 0;
    }
    return SUCCEEDED(host_handle->host->webview->ExecuteScript(as_wide(script), nullptr)) ? 1 : 0;
}

NWV_EXPORT int nwv_quick_eval_js(
    void *handle,
    int request_id,
    const void *script,
    nwv_quick_js_callback callback,
    void *user_data
) {
#if defined(__ICoreWebView2_21_INTERFACE_DEFINED__)
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || !script || !callback) {
        return 0;
    }
    auto host = host_handle->host;
    if (host->destroyed || !host->webview21) {
        return 0;
    }

    return SUCCEEDED(host->webview21->ExecuteScriptWithResult(
        as_wide(script),
        Callback<ICoreWebView2ExecuteScriptWithResultCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host), request_id, callback, user_data](
                HRESULT status,
                ICoreWebView2ExecuteScriptResult *result
            ) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                BOOL success = FALSE;
                if (FAILED(status) || !result || FAILED(result->get_Succeeded(&success))) {
                    callback(user_data, request_id, 0, L"WebView2 script execution failed.");
                    return S_OK;
                }

                LPWSTR text = nullptr;
                if (success) {
                    if (SUCCEEDED(result->get_ResultAsJson(&text)) && text) {
                        callback(user_data, request_id, 1, text);
                    } else {
                        callback(user_data, request_id, 0, L"WebView2 returned no JSON result.");
                    }
                } else {
                    ComPtr<ICoreWebView2ScriptException> exception;
                    if (SUCCEEDED(result->get_Exception(&exception)) && exception) {
                        exception->get_Message(&text);
                    }
                    callback(
                        user_data, request_id, 0,
                        text && *text ? text : L"JavaScript threw an exception."
                    );
                }
                CoTaskMemFree(text);
                return S_OK;
            }
        ).Get()
    )) ? 1 : 0;
#else
    (void)handle;
    (void)request_id;
    (void)script;
    (void)callback;
    (void)user_data;
    return 0;
#endif
}

NWV_EXPORT int nwv_quick_stop(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    return host_handle && !host_handle->host->destroyed && host_handle->host->webview
        && SUCCEEDED(host_handle->host->webview->Stop()) ? 1 : 0;
}

NWV_EXPORT void nwv_quick_set_visible(void *handle, int visible) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;
    if (!host->destroyed && host->visible != (visible != 0)) {
        host->visible = visible != 0;
        sync_visibility(host.get());
    }
}

NWV_EXPORT void nwv_quick_parent_moved(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle) {
        return;
    }
    auto host = host_handle->host;
    sync_bounds_to_parent(host.get());
    if (!host->destroyed && host->controller) {
        host->controller->NotifyParentWindowPositionChanged();
    }
}

NWV_EXPORT int nwv_quick_focus(void *handle, int reason) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || reason < NWV_QUICK_FOCUS_PROGRAMMATIC
        || reason > NWV_QUICK_FOCUS_PREVIOUS) {
        return 0;
    }
    auto host = host_handle->host;
    if (host->destroyed || !host->controller || !host->visible || !IsWindowVisible(host->hwnd)) {
        return 0;
    }
    auto controller = host->controller;
    return SUCCEEDED(controller->MoveFocus(
        static_cast<COREWEBVIEW2_MOVE_FOCUS_REASON>(reason)
    )) ? 1 : 0;
}

NWV_EXPORT int nwv_add_document_script(void *handle, const void *script) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview || !script) {
        return 0;
    }

    return SUCCEEDED(host_handle->host->webview->AddScriptToExecuteOnDocumentCreated(
        as_wide(script),
        nullptr
    )) ? 1 : 0;
}

NWV_EXPORT int nwv_set_default_context_menu_enabled(void *handle, int enabled) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview) {
        return 0;
    }

    ComPtr<ICoreWebView2Settings> settings;
    if (FAILED(host_handle->host->webview->get_Settings(&settings)) || !settings) {
        return 0;
    }

    return SUCCEEDED(settings->put_AreDefaultContextMenusEnabled(enabled ? TRUE : FALSE)) ? 1 : 0;
}

NWV_EXPORT int nwv_set_devtools_enabled(void *handle, int enabled) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview) {
        return 0;
    }

    ComPtr<ICoreWebView2Settings> settings;
    if (FAILED(host_handle->host->webview->get_Settings(&settings)) || !settings) {
        return 0;
    }

    return SUCCEEDED(settings->put_AreDevToolsEnabled(enabled ? TRUE : FALSE)) ? 1 : 0;
}

NWV_EXPORT int nwv_capture_png(void *handle, int request_id, int x, int y, int width, int height) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview) {
        return 0;
    }

    auto host = host_handle->host;
    ComPtr<IStream> stream;
    stream.Attach(SHCreateMemStream(nullptr, 0));
    if (!stream) {
        emit_capture(host.get(), request_id, false, {}, L"Failed to create capture stream.");
        return 0;
    }

    HRESULT hr = host->webview->CapturePreview(
        COREWEBVIEW2_CAPTURE_PREVIEW_IMAGE_FORMAT_PNG,
        stream.Get(),
        Callback<ICoreWebView2CapturePreviewCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host), stream, request_id, x, y, width, height](
                HRESULT error_code
            ) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                if (FAILED(error_code)) {
                    emit_capture(host.get(), request_id, false, {}, L"WebView2 CapturePreview failed.");
                    return S_OK;
                }

                std::vector<uint8_t> full_png;
                if (!stream_to_bytes(stream.Get(), full_png) || full_png.empty()) {
                    emit_capture(host.get(), request_id, false, {}, L"Failed to read captured PNG.");
                    return S_OK;
                }

                std::vector<uint8_t> result_png;
                std::wstring crop_error;
                if (!encode_crop_png(full_png, x, y, width, height, result_png, crop_error)) {
                    emit_capture(host.get(), request_id, false, {}, crop_error.c_str());
                    return S_OK;
                }

                emit_capture(host.get(), request_id, true, result_png);
                return S_OK;
            }
        ).Get()
    );

    if (FAILED(hr)) {
        emit_capture(host.get(), request_id, false, {}, L"Failed to start WebView2 CapturePreview.");
        return 0;
    }
    return 1;
}

NWV_EXPORT int nwv_capture_jpeg(void *handle, int request_id) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview) {
        return 0;
    }

    auto host = host_handle->host;
    ComPtr<IStream> stream;
    stream.Attach(SHCreateMemStream(nullptr, 0));
    if (!stream) {
        emit_capture(host.get(), request_id, false, {}, L"Failed to create capture stream.");
        return 0;
    }

    HRESULT hr = host->webview->CapturePreview(
        COREWEBVIEW2_CAPTURE_PREVIEW_IMAGE_FORMAT_JPEG,
        stream.Get(),
        Callback<ICoreWebView2CapturePreviewCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host), stream, request_id](HRESULT error_code) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                if (FAILED(error_code)) {
                    emit_capture(host.get(), request_id, false, {}, L"WebView2 JPEG CapturePreview failed.");
                    return S_OK;
                }

                std::vector<uint8_t> jpeg;
                if (!stream_to_bytes(stream.Get(), jpeg) || jpeg.empty()) {
                    emit_capture(host.get(), request_id, false, {}, L"Failed to read captured JPEG.");
                    return S_OK;
                }

                emit_capture(host.get(), request_id, true, jpeg);
                return S_OK;
            }
        ).Get()
    );

    if (FAILED(hr)) {
        emit_capture(host.get(), request_id, false, {}, L"Failed to start WebView2 JPEG CapturePreview.");
        return 0;
    }
    return 1;
}

NWV_EXPORT int nwv_start_frame_stream(void *handle, int quality, int max_width, int max_height, int every_nth_frame) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview) {
        return 0;
    }

    auto host = host_handle->host;
    auto params = make_screencast_params(quality, max_width, max_height, every_nth_frame);
    if (host->requested_screencast == params) {
        return 1;
    }
    host->requested_screencast = std::move(params);
    ++host->frame_stream_generation;
    detach_frame_stream_receiver(host.get());
    return update_frame_stream(host, false) ? 1 : 0;
}

NWV_EXPORT int nwv_stop_frame_stream(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview) {
        return 0;
    }

    auto host = host_handle->host;
    clear_frame_stream_request(host.get());
    update_frame_stream(host, true);
    return 1;
}

NWV_EXPORT int nwv_set_cookie(void *handle, const nwv_cookie *cookie) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview2 || !cookie) {
        return 0;
    }

    ComPtr<ICoreWebView2CookieManager> cookie_manager;
    if (FAILED(host_handle->host->webview2->get_CookieManager(&cookie_manager)) || !cookie_manager) {
        return 0;
    }

    ComPtr<ICoreWebView2Cookie> native_cookie;
    HRESULT hr = cookie_manager->CreateCookie(
        as_wide_or_empty(cookie->name),
        as_wide_or_empty(cookie->value),
        as_wide_or_empty(cookie->domain),
        as_wide_or_empty(cookie->path),
        &native_cookie
    );
    if (FAILED(hr) || !native_cookie) {
        return 0;
    }

    if (cookie->expires > 0) {
        native_cookie->put_Expires(cookie->expires);
    }
    native_cookie->put_IsSecure(cookie->secure ? TRUE : FALSE);
    native_cookie->put_IsHttpOnly(cookie->http_only ? TRUE : FALSE);
    native_cookie->put_SameSite(static_cast<COREWEBVIEW2_COOKIE_SAME_SITE_KIND>(cookie->same_site));

    return SUCCEEDED(cookie_manager->AddOrUpdateCookie(native_cookie.Get())) ? 1 : 0;
}

NWV_EXPORT int nwv_clear_cookies(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || host_handle->host->destroyed || !host_handle->host->webview2) {
        return 0;
    }

    ComPtr<ICoreWebView2CookieManager> cookie_manager;
    if (FAILED(host_handle->host->webview2->get_CookieManager(&cookie_manager)) || !cookie_manager) {
        return 0;
    }

    return SUCCEEDED(cookie_manager->DeleteAllCookies()) ? 1 : 0;
}

NWV_EXPORT int nwv_clear_site_cookies(void *handle, const void *url, int request_id) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (!host_handle || !url || request_id <= 0) {
        return 0;
    }
    auto host = host_handle->host;
    if (host->destroyed || !host->callback || !host->webview2) {
        return 0;
    }

    LPWSTR source = nullptr;
    const HRESULT result = host->webview->get_Source(&source);
    const std::wstring current = source ? source : L"";
    CoTaskMemFree(source);
    // WebView2 canonicalizes HTTP(S) sources. Never pass an empty URI,
    // which would select every cookie in the profile.
    if (FAILED(result) || current != as_wide(url)
        || (current.rfind(L"https://", 0) != 0 && current.rfind(L"http://", 0) != 0)) {
        return 0;
    }

    ComPtr<ICoreWebView2CookieManager> manager;
    if (FAILED(host->webview2->get_CookieManager(&manager)) || !manager) {
        return 0;
    }
    return SUCCEEDED(manager->GetCookies(
        current.c_str(),
        Callback<ICoreWebView2GetCookiesCompletedHandler>(
            [weak_host = std::weak_ptr<Host>(host), current, request_id](
                HRESULT status, ICoreWebView2CookieList *cookies
            ) -> HRESULT {
                auto host = weak_host.lock();
                if (!host || host->destroyed) {
                    return S_OK;
                }
                UINT count = 0;
                if (FAILED(status) || !cookies || FAILED(cookies->get_Count(&count))) {
                    complete_site_cookies(host.get(), request_id, false);
                } else if (count == 0) {
                    complete_site_cookies(host.get(), request_id, true);
                } else if (!delete_site_cookies(host, current, request_id, cookies, count)) {
                    complete_site_cookies(host.get(), request_id, false);
                }
                return S_OK;
            }
        ).Get()
    ));
}

NWV_EXPORT int nwv_can_go_back(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    BOOL can_go_back = FALSE;
    if (host_handle && !host_handle->host->destroyed && host_handle->host->webview) {
        host_handle->host->webview->get_CanGoBack(&can_go_back);
    }
    return can_go_back ? 1 : 0;
}

NWV_EXPORT int nwv_can_go_forward(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    BOOL can_go_forward = FALSE;
    if (host_handle && !host_handle->host->destroyed && host_handle->host->webview) {
        host_handle->host->webview->get_CanGoForward(&can_go_forward);
    }
    return can_go_forward ? 1 : 0;
}

NWV_EXPORT int nwv_set_zoom_factor(void *handle, double factor) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    if (
        !host_handle
        || host_handle->host->destroyed
        || !host_handle->host->controller
        || !std::isfinite(factor)
        || factor < 0.25
        || factor > 5.0
    ) {
        return 0;
    }
    return SUCCEEDED(host_handle->host->controller->put_ZoomFactor(factor)) ? 1 : 0;
}

NWV_EXPORT double nwv_get_zoom_factor(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    double factor = 0.0;
    if (
        !host_handle
        || host_handle->host->destroyed
        || !host_handle->host->controller
        || FAILED(host_handle->host->controller->get_ZoomFactor(&factor))
    ) {
        return 0.0;
    }
    return factor;
}

} // extern "C"
