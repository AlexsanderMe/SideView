#pragma once

#include <stdint.h>
#include <stddef.h>

#ifdef _WIN32
#define NWV_EXPORT __declspec(dllexport)
#else
#define NWV_EXPORT __attribute__((visibility("default")))
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef enum nwv_event_type {
    NWV_EVENT_READY = 1,
    NWV_EVENT_NAVIGATION_STARTED = 2,
    NWV_EVENT_NAVIGATION_FINISHED = 3,
    NWV_EVENT_NAVIGATION_FAILED = 4,
    NWV_EVENT_TITLE_CHANGED = 5,
    NWV_EVENT_DOWNLOAD_REQUESTED = 6,
    NWV_EVENT_NEW_WINDOW_REQUESTED = 7,
    NWV_EVENT_SCRIPT_MESSAGE = 8,
    NWV_EVENT_ZOOM_FACTOR_CHANGED = 9,
    NWV_EVENT_ZOOM_FACTOR_REQUESTED = 10,
    NWV_EVENT_URL_CHANGED = 11,
    NWV_EVENT_HISTORY_CHANGED = 12,
    NWV_EVENT_LOAD_PROGRESS = 13,
    NWV_EVENT_INIT_FAILED = 14,
    NWV_EVENT_MOVE_FOCUS_REQUESTED = 15,
    NWV_EVENT_SITE_COOKIES_CLEARED = 16,
    NWV_EVENT_SITE_COOKIES_FAILED = 17,
    NWV_EVENT_RELOAD_REQUESTED = 18
} nwv_event_type;

/* Event text is UTF-16 on Windows and UTF-8 elsewhere. URL_CHANGED carries the
 * current URL; HISTORY_CHANGED has empty text (query can_go_back/forward).
 * LOAD_PROGRESS carries a decimal integer from 0 to 100, when available.
 * INIT_FAILED carries the error and MOVE_FOCUS_REQUESTED carries "next" or "previous".
 * SITE_COOKIES_CLEARED and SITE_COOKIES_FAILED carry the decimal request ID.
 * RELOAD_REQUESTED carries "reload" (F5) or "clear-site" (Ctrl+F5). */
typedef void (*nwv_event_callback)(void *user_data, int event_type, const void *message);
typedef int (*nwv_policy_callback)(void *user_data, int event_type, const void *message);
typedef void (*nwv_quick_js_callback)(void *user_data, int request_id, int success, const void *result_or_error);

/* NEXT and PREVIOUS are supported by the Windows backend. */
typedef enum nwv_quick_focus_reason {
    NWV_QUICK_FOCUS_PROGRAMMATIC = 0,
    NWV_QUICK_FOCUS_NEXT = 1,
    NWV_QUICK_FOCUS_PREVIOUS = 2
} nwv_quick_focus_reason;
typedef void (*nwv_capture_callback)(
    void *user_data,
    int request_id,
    int success,
    const uint8_t *data,
    size_t size,
    const void *error_message
);

typedef struct nwv_options {
    const void *user_data_folder;
    const void *runtime_path;
    const void *session_id;
    int transparent;
} nwv_options;

typedef struct nwv_cookie {
    const void *name;
    const void *value;
    const void *domain;
    const void *path;
    double expires;
    int secure;
    int http_only;
    int same_site;
} nwv_cookie;

/* All functions must be called from the UI thread that creates the handle.
 * Callbacks can run during a native call. Copy borrowed payloads before
 * returning, and queue work that would run a nested event loop. */
NWV_EXPORT void *nwv_create(void *parent_view, const nwv_options *options);
NWV_EXPORT uintptr_t nwv_get_native_view(void *handle);
NWV_EXPORT void nwv_destroy(void *handle);
NWV_EXPORT void nwv_set_event_callback(void *handle, nwv_event_callback callback, void *user_data);
NWV_EXPORT void nwv_set_policy_callback(void *handle, nwv_policy_callback callback, void *user_data);
NWV_EXPORT void nwv_set_capture_callback(void *handle, nwv_capture_callback callback, void *user_data);
NWV_EXPORT void nwv_resize(void *handle, int width, int height);
NWV_EXPORT int nwv_navigate(void *handle, const void *url);
NWV_EXPORT int nwv_set_html(void *handle, const void *html, const void *base_url);
NWV_EXPORT int nwv_reload(void *handle);
NWV_EXPORT int nwv_go_back(void *handle);
NWV_EXPORT int nwv_go_forward(void *handle);
NWV_EXPORT int nwv_eval_js(void *handle, const void *script);
NWV_EXPORT int nwv_add_document_script(void *handle, const void *script);
NWV_EXPORT int nwv_set_default_context_menu_enabled(void *handle, int enabled);
NWV_EXPORT int nwv_set_devtools_enabled(void *handle, int enabled);
NWV_EXPORT int nwv_capture_png(void *handle, int request_id, int x, int y, int width, int height);
NWV_EXPORT int nwv_capture_jpeg(void *handle, int request_id);
NWV_EXPORT int nwv_start_frame_stream(void *handle, int quality, int max_width, int max_height, int every_nth_frame);
NWV_EXPORT int nwv_stop_frame_stream(void *handle);
NWV_EXPORT int nwv_set_cookie(void *handle, const nwv_cookie *cookie);
NWV_EXPORT int nwv_clear_cookies(void *handle);
/* Pass the exact URL_CHANGED HTTP(S) text and a positive request ID. Only cookies
 * applicable to the current URL are targeted. Returns 1 for one asynchronous
 * completion, 0 for rejection without an event. Destroy cancels delivery. */
NWV_EXPORT int nwv_clear_site_cookies(void *handle, const void *url, int request_id);
NWV_EXPORT int nwv_can_go_back(void *handle);
NWV_EXPORT int nwv_can_go_forward(void *handle);
NWV_EXPORT int nwv_set_zoom_factor(void *handle, double factor);
NWV_EXPORT double nwv_get_zoom_factor(void *handle);

#if defined(__linux__)
/* Returns a handle with a realized, unmapped X11 window. The embedding host
 * reparents and maps the XID from nwv_get_native_view when showing it. */
NWV_EXPORT void *nwv_quick_create(const nwv_options *options);
#endif

/* Quick JS completion runs on the UI thread: JSON on success, a diagnostic on
 * failure. Text is borrowed for the duration of the callback. Return 0 means
 * the operation was not accepted and no callback follows. Destroy cancels
 * delivery. */
NWV_EXPORT int nwv_quick_eval_js(void *handle, int request_id, const void *script, nwv_quick_js_callback callback, void *user_data);
NWV_EXPORT int nwv_quick_stop(void *handle);
NWV_EXPORT void nwv_quick_set_visible(void *handle, int visible);
NWV_EXPORT void nwv_quick_parent_moved(void *handle);
NWV_EXPORT int nwv_quick_focus(void *handle, int reason);
/* Quick opt-in after READY, off by default. Consumes the focused browser's reload keys
 * and requests the action from the host instead of reloading directly. */
NWV_EXPORT int nwv_set_reload_shortcuts_enabled(void *handle, int enabled);

#ifdef __cplusplus
}
#endif
