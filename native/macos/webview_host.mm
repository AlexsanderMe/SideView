#include "../native_webview.h"

#import <Cocoa/Cocoa.h>
#import <QuartzCore/CALayer.h>
#import <WebKit/WebKit.h>

#include <algorithm>
#include <arpa/inet.h>
#include <cmath>
#include <memory>

@interface NWVNavigationDelegate : NSObject <WKNavigationDelegate>
@property(nonatomic, assign) void *host;
@end

@interface NWVUIDelegate : NSObject <WKUIDelegate>
@property(nonatomic, assign) void *host;
@end

@interface NWVScriptMessageHandler : NSObject <WKScriptMessageHandler>
@property(nonatomic, assign) void *host;
@end

@interface NWVWebView : WKWebView
@property(nonatomic, assign) void *host;
@end

@interface NWVCaptureParkingView : NSView
@end

@implementation NWVCaptureParkingView

- (NSView *)hitTest:(NSPoint)point {
    (void)point;
    return nil;
}

- (BOOL)isAccessibilityHidden {
    return YES;
}

- (NSArray *)accessibilityChildren {
    return @[];
}

@end

namespace {

struct Host : std::enable_shared_from_this<Host> {
    __weak NSView *presentationParent = nil;
    NSView *container = nil;
    NWVCaptureParkingView *captureParkingView = nil;
    NWVWebView *webview = nil;
    WKWebsiteDataStore *dataStore = nil;
    WKUserContentController *userContentController = nil;
    NWVNavigationDelegate *navigationDelegate = nil;
    NWVUIDelegate *uiDelegate = nil;
    NWVScriptMessageHandler *scriptMessageHandler = nil;
    id reloadMonitor = nil;
    nwv_event_callback callback = nullptr;
    void *callback_user_data = nullptr;
    nwv_policy_callback policy_callback = nullptr;
    void *policy_user_data = nullptr;
    nwv_capture_callback capture_callback = nullptr;
    void *capture_user_data = nullptr;
    bool destroyed = false;
};

struct HostHandle {
    std::shared_ptr<Host> host;
};

std::shared_ptr<Host> get_host(void *handle) {
    return handle ? static_cast<HostHandle *>(handle)->host : nullptr;
}

std::shared_ptr<Host> pin_observed_host(void *pointer) {
    return pointer ? static_cast<Host *>(pointer)->shared_from_this() : nullptr;
}

char observation_context;

NSArray<NSString *> *observed_properties() {
    return @[@"URL", @"title", @"canGoBack", @"canGoForward", @"estimatedProgress"];
}

NSString *as_string(const void *value) {
    if (!value) {
        return nil;
    }
    return [NSString stringWithUTF8String:static_cast<const char *>(value)];
}

bool ask_policy(Host *host, int event_type, NSString *message = @"") {
    if (!host || host->destroyed || !host->policy_callback) {
        return false;
    }

    const bool allowed = host->policy_callback(host->policy_user_data, event_type, [message UTF8String]) != 0;
    return allowed && !host->destroyed;
}

void emit_event(Host *host, int event_type, NSString *message = @"") {
    if (!host || host->destroyed || !host->callback) {
        return;
    }

    host->callback(host->callback_user_data, event_type, [message UTF8String]);
}

void emit_zoom_factor_changed(Host *host, double factor) {
    emit_event(
        host,
        NWV_EVENT_ZOOM_FACTOR_CHANGED,
        [NSString stringWithFormat:@"%.6f", factor]
    );
}

void emit_capture(
    Host *host,
    int requestID,
    BOOL success,
    NSData *data = nil,
    NSString *errorMessage = @""
) {
    if (!host || host->destroyed || !host->capture_callback) {
        return;
    }

    host->capture_callback(
        host->capture_user_data,
        requestID,
        success ? 1 : 0,
        data.length > 0 ? static_cast<const uint8_t *>(data.bytes) : nullptr,
        data.length,
        [errorMessage UTF8String]
    );
}

void resize_host(Host *host, int width, int height) {
    if (!host || host->destroyed || !host->container || !host->webview) {
        return;
    }

    NSRect frame = NSMakeRect(0, 0, std::max(0, width), std::max(0, height));
    [host->container setFrame:frame];
    [host->webview setFrame:frame];
}

void set_quick_rendering(Host *host, bool render) {
    NSView *parent = host->presentationParent;
    if (!render || !parent) {
        host->container.hidden = YES;
        [host->captureParkingView removeFromSuperview];
        return;
    }

    if (![parent isHiddenOrHasHiddenAncestor]) {
        if (host->container.superview != parent) {
            [parent addSubview:host->container];
            host->container.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
            host->container.frame = parent.bounds;
            [host->captureParkingView removeFromSuperview];
        }
        host->container.hidden = NO;
        return;
    }

    NSView *contentView = parent.window.contentView;
    if (!contentView) {
        host->container.hidden = YES;
        return;
    }

    // Keep the WKWebView in the same NSWindow, outside Qt's hidden NSView.
    // The parent clips the full viewport and has no mouse or accessibility target.
    if (!host->captureParkingView) {
        host->captureParkingView = [[NWVCaptureParkingView alloc] initWithFrame:NSZeroRect];
        host->captureParkingView.wantsLayer = YES;
        host->captureParkingView.layer.masksToBounds = YES;
    }
    if (host->captureParkingView.superview != contentView) {
        [contentView addSubview:host->captureParkingView positioned:NSWindowBelow relativeTo:nil];
    }
    if (host->container.superview != host->captureParkingView) {
        host->container.autoresizingMask = NSViewNotSizable;
        [host->captureParkingView addSubview:host->container];
    }
    host->container.hidden = NO;
}

void run_on_main_sync(dispatch_block_t block) {
    if ([NSThread isMainThread]) {
        block();
    } else {
        dispatch_sync(dispatch_get_main_queue(), block);
    }
}

WKWebsiteDataStore *data_store_from_options(const nwv_options *options) {
    NSString *sessionID = options ? as_string(options->session_id) : nil;
    if (sessionID.length == 0) {
        return [WKWebsiteDataStore defaultDataStore];
    }

    NSUUID *uuid = [[NSUUID alloc] initWithUUIDString:sessionID];
    if (!uuid) {
        return [WKWebsiteDataStore defaultDataStore];
    }

    if (@available(macOS 14.0, *)) {
        return [WKWebsiteDataStore dataStoreForIdentifier:uuid];
    }

    return [WKWebsiteDataStore defaultDataStore];
}

NSHTTPCookie *cookie_from_native(const nwv_cookie *cookie) {
    if (!cookie) {
        return nil;
    }

    NSString *name = as_string(cookie->name);
    NSString *value = as_string(cookie->value);
    NSString *domain = as_string(cookie->domain);
    NSString *pathValue = as_string(cookie->path);
    NSString *path = pathValue ? pathValue : @"/";
    if (name.length == 0 || !value || domain.length == 0) {
        return nil;
    }

    NSMutableDictionary<NSHTTPCookiePropertyKey, id> *properties = [@{
        NSHTTPCookieName: name,
        NSHTTPCookieValue: value,
        NSHTTPCookieDomain: domain,
        NSHTTPCookiePath: path,
    } mutableCopy];

    if (cookie->expires > 0) {
        properties[NSHTTPCookieExpires] = [NSDate dateWithTimeIntervalSince1970:cookie->expires];
    }
    if (cookie->secure) {
        properties[NSHTTPCookieSecure] = @"TRUE";
    }
    if (cookie->http_only) {
        properties[(NSHTTPCookiePropertyKey)@"HttpOnly"] = @"TRUE";
    }

    return [NSHTTPCookie cookieWithProperties:properties];
}

void get_site_cookies(
    WKHTTPCookieStore *store, NSURL *url, void (^completion)(NSArray<NSHTTPCookie *> *)
) {
#if __MAC_OS_X_VERSION_MAX_ALLOWED >= 270000
    if (@available(macOS 27.0, *)) {
        [store getCookiesForURL:url completionHandler:completion];
        return;
    }
#endif
    // Earlier WebKit versions only enumerate the store. Keep the encoded
    // request path so an escaped slash cannot create a cookie path boundary.
    NSString *host = url.host.lowercaseString;
    NSString *path = [NSURLComponents componentsWithURL:url resolvingAgainstBaseURL:YES].percentEncodedPath;
    if (!path.length) {
        path = @"/";
    }
    const bool secure = [url.scheme.lowercaseString isEqualToString:@"https"];
    struct in_addr address;
    const bool ip = [host containsString:@":"] || inet_pton(AF_INET, host.UTF8String, &address) == 1;
    [store getAllCookies:^(NSArray<NSHTTPCookie *> *cookies) {
        if (!cookies) {
            completion(nil);
            return;
        }
        NSMutableArray<NSHTTPCookie *> *matches = [NSMutableArray array];
        for (NSHTTPCookie *cookie in cookies) {
            if (cookie.isSecure && !secure) {
                continue;
            }
            NSString *domain = cookie.domain.lowercaseString;
            // Only a leading dot denotes a domain cookie. Host-only cookies
            // must never flow from a parent host to one of its subdomains.
            if ([domain hasPrefix:@"."]) {
                if (![host isEqualToString:[domain substringFromIndex:1]] && (ip || ![host hasSuffix:domain])) {
                    continue;
                }
            } else if (![host isEqualToString:domain]) {
                continue;
            }
            NSString *prefix = cookie.path;
            if (prefix.length && [path hasPrefix:prefix]
                && (path.length == prefix.length || [prefix hasSuffix:@"/"]
                    || [path characterAtIndex:prefix.length] == '/')) {
                [matches addObject:cookie];
            }
        }
        completion(matches);
    }];
}

void remove_reload_monitor(Host *host) {
    if (host->reloadMonitor) {
        [NSEvent removeMonitor:host->reloadMonitor];
        host->reloadMonitor = nil;
    }
}

int capture_snapshot(void *handle, int request_id, bool jpeg, int x, int y, int width, int height) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !host->webview) {
        return 0;
    }

    const std::weak_ptr<Host> weak_host = host;
    dispatch_async(dispatch_get_main_queue(), ^{
        auto host = weak_host.lock();
        if (!host || host->destroyed || !host->webview) {
            return;
        }

        WKSnapshotConfiguration *configuration = [[WKSnapshotConfiguration alloc] init];
        configuration.afterScreenUpdates = YES;

        if (width > 0 && height > 0) {
            NSRect bounds = host->webview.bounds;
            CGFloat rectX = MAX(0, x);
            CGFloat rectY = MAX(0, y);
            CGFloat rectWidth = MIN((CGFloat)width, NSWidth(bounds) - rectX);
            CGFloat rectHeight = MIN((CGFloat)height, NSHeight(bounds) - rectY);

            if (rectWidth <= 0 || rectHeight <= 0) {
                emit_capture(host.get(), request_id, NO, nil, @"Capture region is outside the webview bounds.");
                return;
            }

            if (![host->webview isFlipped]) {
                rectY = NSHeight(bounds) - rectY - rectHeight;
            }
            configuration.rect = NSMakeRect(rectX, rectY, rectWidth, rectHeight);
        }

        [host->webview takeSnapshotWithConfiguration:configuration completionHandler:^(NSImage *snapshot, NSError *error) {
            auto host = weak_host.lock();
            if (!host || host->destroyed) {
                return;
            }
            if (error || !snapshot) {
                NSString *description = error.localizedDescription;
                emit_capture(
                    host.get(),
                    request_id,
                    NO,
                    nil,
                    description ?: (jpeg ? @"WKWebView JPEG snapshot failed." : @"WKWebView snapshot failed.")
                );
                return;
            }

            NSData *tiffData = [snapshot TIFFRepresentation];
            NSBitmapImageRep *bitmap = tiffData ? [NSBitmapImageRep imageRepWithData:tiffData] : nil;
            const auto format = jpeg ? NSBitmapImageFileTypeJPEG : NSBitmapImageFileTypePNG;
            NSDictionary *properties = jpeg ? @{NSImageCompressionFactor: @0.72} : @{};
            NSData *image = [bitmap representationUsingType:format properties:properties];

            if (image.length == 0) {
                NSString *message = jpeg ? @"Failed to encode WKWebView snapshot as JPEG."
                                         : @"Failed to encode WKWebView snapshot as PNG.";
                emit_capture(host.get(), request_id, NO, nil, message);
                return;
            }

            emit_capture(host.get(), request_id, YES, image);
        }];
    });
    return 1;
}

} // namespace

@implementation NWVNavigationDelegate

- (void)webView:(WKWebView *)webView didStartProvisionalNavigation:(WKNavigation *)navigation {
    auto nativeHost = pin_observed_host(self.host);
    NSString *urlValue = webView.URL.absoluteString;
    NSString *url = urlValue ? urlValue : @"";
    emit_event(nativeHost.get(), NWV_EVENT_NAVIGATION_STARTED, url);
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    auto nativeHost = pin_observed_host(self.host);
    NSString *url = webView.URL.absoluteString;
    emit_event(nativeHost.get(), NWV_EVENT_NAVIGATION_FINISHED, url ? url : @"");
}

- (void)webView:(WKWebView *)webView didFailNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    auto nativeHost = pin_observed_host(self.host);
    NSString *description = error.localizedDescription;
    emit_event(nativeHost.get(), NWV_EVENT_NAVIGATION_FAILED, description ? description : @"Navigation failed");
}

- (void)webView:(WKWebView *)webView didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    auto nativeHost = pin_observed_host(self.host);
    NSString *description = error.localizedDescription;
    emit_event(nativeHost.get(), NWV_EVENT_NAVIGATION_FAILED, description ? description : @"Navigation failed");
}

- (void)webView:(WKWebView *)webView
    decidePolicyForNavigationResponse:(WKNavigationResponse *)navigationResponse
                      decisionHandler:(void (^)(WKNavigationResponsePolicy))decisionHandler {
    auto nativeHost = pin_observed_host(self.host);
    NSString *urlValue = navigationResponse.response.URL.absoluteString;
    NSString *url = urlValue ? urlValue : @"";

    if (!navigationResponse.canShowMIMEType) {
        emit_event(nativeHost.get(), NWV_EVENT_DOWNLOAD_REQUESTED, url);
        decisionHandler(ask_policy(nativeHost.get(), NWV_EVENT_DOWNLOAD_REQUESTED, url)
            ? WKNavigationResponsePolicyAllow
            : WKNavigationResponsePolicyCancel);
        return;
    }

    decisionHandler(WKNavigationResponsePolicyAllow);
}

@end

@implementation NWVUIDelegate

- (WKWebView *)webView:(WKWebView *)webView
    createWebViewWithConfiguration:(WKWebViewConfiguration *)configuration
               forNavigationAction:(WKNavigationAction *)navigationAction
                    windowFeatures:(WKWindowFeatures *)windowFeatures {
    auto nativeHost = pin_observed_host(self.host);
    NSString *urlValue = navigationAction.request.URL.absoluteString;
    NSString *url = urlValue ? urlValue : @"";
    emit_event(nativeHost.get(), NWV_EVENT_NEW_WINDOW_REQUESTED, url);
    return nil;
}

@end

@implementation NWVScriptMessageHandler

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    auto nativeHost = pin_observed_host(self.host);
    id body = message.body;
    NSString *text = nil;

    if ([body isKindOfClass:[NSString class]]) {
        text = (NSString *)body;
    } else if ([NSJSONSerialization isValidJSONObject:body]) {
        NSData *data = [NSJSONSerialization dataWithJSONObject:body options:0 error:nil];
        if (data) {
            text = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
        }
    } else if (body) {
        text = [body description];
    }

    emit_event(nativeHost.get(), NWV_EVENT_SCRIPT_MESSAGE, text ? text : @"");
}

@end

@implementation NWVWebView

- (void)observeValueForKeyPath:(NSString *)keyPath
                     ofObject:(id)object
                       change:(NSDictionary<NSKeyValueChangeKey, id> *)change
                      context:(void *)context {
    if (context != &observation_context) {
        [super observeValueForKeyPath:keyPath ofObject:object change:change context:context];
        return;
    }

    auto host = pin_observed_host(self.host);
    if ([keyPath isEqualToString:@"URL"]) {
        emit_event(host.get(), NWV_EVENT_URL_CHANGED, self.URL.absoluteString ?: @"");
    } else if ([keyPath isEqualToString:@"title"]) {
        emit_event(host.get(), NWV_EVENT_TITLE_CHANGED, self.title ?: @"");
    } else if ([keyPath isEqualToString:@"estimatedProgress"]) {
        const double fraction = self.estimatedProgress;
        const double bounded = std::isfinite(fraction) ? std::clamp(fraction, 0.0, 1.0) : 0.0;
        const int progress = static_cast<int>(std::lround(bounded * 100));
        emit_event(host.get(), NWV_EVENT_LOAD_PROGRESS, [NSString stringWithFormat:@"%d", progress]);
    } else {
        emit_event(host.get(), NWV_EVENT_HISTORY_CHANGED);
    }
}

- (void)magnifyWithEvent:(NSEvent *)event {
    auto host = pin_observed_host(self.host);
    [super magnifyWithEvent:event];
    if (!host || host->destroyed) {
        return;
    }
    double factor = std::clamp(static_cast<double>(self.magnification), 0.25, 5.0);
    if (self.magnification != factor) {
        self.magnification = factor;
    }
    emit_zoom_factor_changed(host.get(), factor);
}

@end

extern "C" {

NWV_EXPORT void *nwv_create(void *parent_view, const nwv_options *options) {
    if (!parent_view) {
        return nullptr;
    }
    auto host = std::make_shared<Host>();

    run_on_main_sync(^{
        NSView *parent = (__bridge NSView *)parent_view;
        host->presentationParent = parent;

        NSRect frame = parent.bounds;
        host->container = [[NSView alloc] initWithFrame:frame];
        host->container.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;

        WKWebViewConfiguration *configuration = [[WKWebViewConfiguration alloc] init];
        configuration.allowsAirPlayForMediaPlayback = YES;
        host->dataStore = data_store_from_options(options);
        configuration.websiteDataStore = host->dataStore;
        host->userContentController = [[WKUserContentController alloc] init];
        host->scriptMessageHandler = [[NWVScriptMessageHandler alloc] init];
        host->scriptMessageHandler.host = host.get();
        [host->userContentController addScriptMessageHandler:host->scriptMessageHandler name:@"nativeWebView"];
        configuration.userContentController = host->userContentController;

        if (@available(macOS 10.12, *)) {
            configuration.mediaTypesRequiringUserActionForPlayback = WKAudiovisualMediaTypeNone;
        }

        host->webview = [[NWVWebView alloc] initWithFrame:frame configuration:configuration];
        host->webview.host = host.get();
        host->webview.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
        host->webview.allowsMagnification = YES;

        if (options && options->transparent) {
            host->webview.wantsLayer = YES;
            host->webview.layer.opaque = NO;
            host->webview.layer.backgroundColor = NSColor.clearColor.CGColor;
            if (@available(macOS 11.0, *)) {
                host->webview.underPageBackgroundColor = NSColor.clearColor;
            }
        }

        host->navigationDelegate = [[NWVNavigationDelegate alloc] init];
        host->navigationDelegate.host = host.get();
        host->webview.navigationDelegate = host->navigationDelegate;
        host->uiDelegate = [[NWVUIDelegate alloc] init];
        host->uiDelegate.host = host.get();
        host->webview.UIDelegate = host->uiDelegate;

        [host->container addSubview:host->webview];
        [parent addSubview:host->container];
        for (NSString *keyPath in observed_properties()) {
            [host->webview addObserver:host->webview
                           forKeyPath:keyPath
                              options:0
                              context:&observation_context];
        }
    });

    return new HostHandle { host };
}

NWV_EXPORT uintptr_t nwv_get_native_view(void *handle) {
    auto host = get_host(handle);
    return host && !host->destroyed && host->container
        ? reinterpret_cast<uintptr_t>((__bridge void *)host->container)
        : 0;
}

NWV_EXPORT void nwv_destroy(void *handle) {
    auto *host_handle = static_cast<HostHandle *>(handle);
    auto host = get_host(handle);
    if (!host || host->destroyed) {
        return;
    }

    run_on_main_sync(^{
        host->destroyed = true;
        remove_reload_monitor(host.get());
        host->callback = nullptr;
        host->policy_callback = nullptr;
        host->capture_callback = nullptr;
        host->webview.host = nullptr;
        host->navigationDelegate.host = nullptr;
        host->uiDelegate.host = nullptr;
        host->scriptMessageHandler.host = nullptr;
        for (NSString *keyPath in observed_properties()) {
            [host->webview removeObserver:host->webview forKeyPath:keyPath context:&observation_context];
        }
        host->webview.navigationDelegate = nil;
        host->webview.UIDelegate = nil;
        [host->webview stopLoading];
        [host->userContentController removeScriptMessageHandlerForName:@"nativeWebView"];
        [host->webview removeFromSuperview];
        [host->container removeFromSuperview];
        [host->captureParkingView removeFromSuperview];
        host->captureParkingView = nil;
        host->webview = nil;
        host->dataStore = nil;
        host->userContentController = nil;
        host->container = nil;
        host->navigationDelegate = nil;
        host->uiDelegate = nil;
        host->scriptMessageHandler = nil;
    });

    delete host_handle;
}

NWV_EXPORT void nwv_set_event_callback(void *handle, nwv_event_callback callback, void *user_data) {
    auto host = get_host(handle);
    if (!host) {
        return;
    }

    host->callback = callback;
    host->callback_user_data = user_data;
    emit_event(host.get(), NWV_EVENT_READY);
}

NWV_EXPORT void nwv_set_policy_callback(void *handle, nwv_policy_callback callback, void *user_data) {
    auto host = get_host(handle);
    if (!host) {
        return;
    }

    host->policy_callback = callback;
    host->policy_user_data = user_data;
}

NWV_EXPORT void nwv_set_capture_callback(void *handle, nwv_capture_callback callback, void *user_data) {
    auto host = get_host(handle);
    if (!host) {
        return;
    }

    host->capture_callback = callback;
    host->capture_user_data = user_data;
}

NWV_EXPORT void nwv_resize(void *handle, int width, int height) {
    auto host = get_host(handle);
    run_on_main_sync(^{
        resize_host(host.get(), width, height);
    });
}

NWV_EXPORT int nwv_navigate(void *handle, const void *url) {
    auto host = get_host(handle);
    NSString *urlString = as_string(url);
    if (!host || host->destroyed || !urlString) {
        return 0;
    }

    run_on_main_sync(^{
        NSURL *nsurl = [NSURL URLWithString:urlString];
        if (nsurl) {
            [host->webview loadRequest:[NSURLRequest requestWithURL:nsurl]];
        }
    });

    return 1;
}

NWV_EXPORT int nwv_set_html(void *handle, const void *html, const void *base_url) {
    auto host = get_host(handle);
    NSString *htmlString = as_string(html);
    NSString *baseString = as_string(base_url);
    if (!host || host->destroyed || !htmlString) {
        return 0;
    }

    run_on_main_sync(^{
        NSURL *baseURL = baseString ? [NSURL URLWithString:baseString] : nil;
        [host->webview loadHTMLString:htmlString baseURL:baseURL];
    });

    return 1;
}

NWV_EXPORT int nwv_set_reload_shortcuts_enabled(void *handle, int enabled) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !host->webview) {
        return 0;
    }
    if (!enabled) {
        remove_reload_monitor(host.get());
        return 1;
    }
    if (host->reloadMonitor) {
        return 1;
    }

    // WebKit may focus an internal view. Intercept before AppKit dispatches
    // to it, but leave other windows and responders alone.
    const std::weak_ptr<Host> weak_host = host;
    host->reloadMonitor = [NSEvent addLocalMonitorForEventsMatchingMask:NSEventMaskKeyDown
        handler:^NSEvent *(NSEvent *event) {
            NSString *key = event.charactersIgnoringModifiers;
            if (key.length != 1 || [key characterAtIndex:0] != NSF5FunctionKey
                || (event.modifierFlags & (NSEventModifierFlagShift | NSEventModifierFlagOption
                                          | NSEventModifierFlagCommand))) {
                return event;
            }
            auto current = weak_host.lock();
            NSResponder *responder = event.window.firstResponder;
            if (!current || current->destroyed || !current->callback || event.window != current->webview.window
                || ![responder isKindOfClass:NSView.class]
                || ![(NSView *)responder isDescendantOf:current->webview]) {
                return event;
            }
            if (!event.isARepeat) {
                const bool control = (event.modifierFlags & NSEventModifierFlagControl) != 0;
                emit_event(current.get(), NWV_EVENT_RELOAD_REQUESTED, control ? @"clear-site" : @"reload");
            }
            return nil;
        }];
    return host->reloadMonitor != nil;
}

NWV_EXPORT int nwv_reload(void *handle) {
    auto host = get_host(handle);
    if (!host || host->destroyed) {
        return 0;
    }
    run_on_main_sync(^{
        [host->webview reload];
    });
    return 1;
}

NWV_EXPORT int nwv_go_back(void *handle) {
    auto host = get_host(handle);
    if (!host || host->destroyed) {
        return 0;
    }
    run_on_main_sync(^{
        [host->webview goBack];
    });
    return 1;
}

NWV_EXPORT int nwv_go_forward(void *handle) {
    auto host = get_host(handle);
    if (!host || host->destroyed) {
        return 0;
    }
    run_on_main_sync(^{
        [host->webview goForward];
    });
    return 1;
}

NWV_EXPORT int nwv_eval_js(void *handle, const void *script) {
    auto host = get_host(handle);
    NSString *scriptString = as_string(script);
    if (!host || host->destroyed || !scriptString) {
        return 0;
    }
    run_on_main_sync(^{
        [host->webview evaluateJavaScript:scriptString completionHandler:nil];
    });
    return 1;
}

NWV_EXPORT int nwv_quick_eval_js(
    void *handle,
    int request_id,
    const void *script,
    nwv_quick_js_callback callback,
    void *user_data
) {
    auto host = get_host(handle);
    NSString *source = as_string(script);
    if (!host || host->destroyed || !host->webview || !source || !callback) {
        return 0;
    }

    const std::weak_ptr<Host> weak_host = host;
    run_on_main_sync(^{
        [host->webview evaluateJavaScript:source completionHandler:^(id value, NSError *error) {
            auto current_host = weak_host.lock();
            if (!current_host || current_host->destroyed) {
                return;
            }

            if (error) {
                id detail = error.userInfo[@"WKJavaScriptExceptionMessage"];
                const char *text = [detail isKindOfClass:NSString.class] ? [detail UTF8String] : nullptr;
                if (!text || !*text) {
                    text = error.localizedDescription.UTF8String;
                }
                callback(user_data, request_id, 0, text && *text ? text : "WKWebView script execution failed.");
                return;
            }

            id json_value = value ?: NSNull.null;
            NSString *json = nil;
            if ([NSJSONSerialization isValidJSONObject:@[json_value]]) {
                NSData *data = [NSJSONSerialization dataWithJSONObject:json_value
                                                               options:NSJSONWritingFragmentsAllowed
                                                                 error:nullptr];
                if (data) {
                    json = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
                }
            }
            callback(
                user_data, request_id, json ? 1 : 0,
                (json ?: @"JavaScript result is not JSON-serializable.").UTF8String
            );
        }];
    });
    return 1;
}

NWV_EXPORT int nwv_quick_stop(void *handle) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !host->webview) {
        return 0;
    }
    run_on_main_sync(^{
        [host->webview stopLoading];
    });
    return 1;
}

NWV_EXPORT int nwv_quick_supports_hidden_projection() {
    return 1;
}

NWV_EXPORT void nwv_quick_set_visible(void *handle, int visible) {
    auto host = get_host(handle);
    if (host && !host->destroyed) {
        run_on_main_sync(^{
            set_quick_rendering(host.get(), visible != 0);
        });
    }
}

NWV_EXPORT void nwv_quick_parent_moved(void *) {
    // AppKit propagates geometry and backing-scale changes through the view hierarchy.
}

NWV_EXPORT int nwv_quick_focus(void *handle, int reason) {
    auto host = get_host(handle);
    if (!host || host->destroyed || reason != NWV_QUICK_FOCUS_PROGRAMMATIC) {
        return 0;
    }
    __block BOOL accepted = NO;
    run_on_main_sync(^{
        NSView *parent = host->presentationParent;
        if (parent && host->container.superview == parent
            && ![host->webview isHiddenOrHasHiddenAncestor]) {
            accepted = [host->webview.window makeFirstResponder:host->webview];
        }
    });
    return accepted ? 1 : 0;
}

NWV_EXPORT int nwv_add_document_script(void *handle, const void *script) {
    auto host = get_host(handle);
    NSString *scriptString = as_string(script);
    if (!host || host->destroyed || !host->userContentController || !scriptString) {
        return 0;
    }

    run_on_main_sync(^{
        WKUserScript *userScript = [[WKUserScript alloc]
            initWithSource:scriptString
            injectionTime:WKUserScriptInjectionTimeAtDocumentStart
            forMainFrameOnly:NO
        ];
        [host->userContentController addUserScript:userScript];
    });
    return 1;
}

NWV_EXPORT int nwv_set_default_context_menu_enabled(void *handle, int enabled) {
    auto host = get_host(handle);
    if (!host || host->destroyed) {
        return 0;
    }

    if (!enabled) {
        return nwv_add_document_script(handle, "document.addEventListener('contextmenu', function(e){ e.preventDefault(); }, true);");
    }
    return 1;
}

NWV_EXPORT int nwv_set_devtools_enabled(void *handle, int enabled) {
    (void)enabled;
    return handle ? 1 : 0;
}

NWV_EXPORT int nwv_capture_png(void *handle, int request_id, int x, int y, int width, int height) {
    return capture_snapshot(handle, request_id, false, x, y, width, height);
}

NWV_EXPORT int nwv_capture_jpeg(void *handle, int request_id) {
    return capture_snapshot(handle, request_id, true, 0, 0, 0, 0);
}

NWV_EXPORT int nwv_start_frame_stream(void *, int, int, int, int) {
    return 0;
}

NWV_EXPORT int nwv_stop_frame_stream(void *) {
    return 1;
}

NWV_EXPORT int nwv_set_cookie(void *handle, const nwv_cookie *cookie) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !host->dataStore || !cookie) {
        return 0;
    }

    __block BOOL accepted = NO;
    run_on_main_sync(^{
        NSHTTPCookie *nativeCookie = cookie_from_native(cookie);
        if (!nativeCookie) {
            accepted = NO;
            return;
        }

        [host->dataStore.httpCookieStore setCookie:nativeCookie completionHandler:^{
        }];
        accepted = YES;
    });
    return accepted ? 1 : 0;
}

NWV_EXPORT int nwv_clear_cookies(void *handle) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !host->dataStore) {
        return 0;
    }

    run_on_main_sync(^{
        WKHTTPCookieStore *cookie_store = host->dataStore.httpCookieStore;
        [cookie_store getAllCookies:^(NSArray<NSHTTPCookie *> *cookies) {
            for (NSHTTPCookie *cookie in cookies) {
                [cookie_store deleteCookie:cookie completionHandler:^{
                }];
            }
        }];
    });
    return 1;
}

NWV_EXPORT int nwv_clear_site_cookies(void *handle, const void *url, int request_id) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !host->callback || !url || request_id <= 0) {
        return 0;
    }
    NSURL *current = host->webview.URL;
    NSString *scheme = current.scheme.lowercaseString;
    WKHTTPCookieStore *store = host->dataStore.httpCookieStore;
    if (!store || !current.host.length || ![current.absoluteString isEqualToString:as_string(url)]
        || (![scheme isEqualToString:@"http"] && ![scheme isEqualToString:@"https"])) {
        return 0;
    }

    const std::weak_ptr<Host> weak_host = host;
    auto complete = ^(bool success) {
        auto owner = weak_host.lock();
        emit_event(owner.get(), success ? NWV_EVENT_SITE_COOKIES_CLEARED : NWV_EVENT_SITE_COOKIES_FAILED,
                   [NSString stringWithFormat:@"%d", request_id]);
    };
    get_site_cookies(store, current, ^(NSArray<NSHTTPCookie *> *cookies) {
        auto owner = weak_host.lock();
        if (!owner || owner->destroyed) {
            return;
        }
        if (!cookies.count) {
            complete(cookies != nil);
            return;
        }
        // WKHTTPCookieStore signals completion without a deletion result.
        // Verify the scope once after every deletion has completed.
        dispatch_group_t deletes = dispatch_group_create();
        for (NSHTTPCookie *cookie in cookies) {
            dispatch_group_enter(deletes);
            [store deleteCookie:cookie completionHandler:^{
                dispatch_group_leave(deletes);
            }];
        }
        dispatch_group_notify(deletes, dispatch_get_main_queue(), ^{
            auto live = weak_host.lock();
            if (live && !live->destroyed) {
                get_site_cookies(store, current, ^(NSArray<NSHTTPCookie *> *remaining) {
                    complete(remaining && !remaining.count);
                });
            }
        });
    });
    return 1;
}

NWV_EXPORT int nwv_can_go_back(void *handle) {
    auto host = get_host(handle);
    return host && !host->destroyed && host->webview.canGoBack ? 1 : 0;
}

NWV_EXPORT int nwv_can_go_forward(void *handle) {
    auto host = get_host(handle);
    return host && !host->destroyed && host->webview.canGoForward ? 1 : 0;
}

NWV_EXPORT int nwv_set_zoom_factor(void *handle, double factor) {
    auto host = get_host(handle);
    if (!host || host->destroyed || !std::isfinite(factor) || factor < 0.25 || factor > 5.0) {
        return 0;
    }

    __block BOOL applied = NO;
    run_on_main_sync(^{
        host->webview.magnification = factor;
        applied = YES;
    });
    return applied ? 1 : 0;
}

NWV_EXPORT double nwv_get_zoom_factor(void *handle) {
    auto host = get_host(handle);
    if (!host || host->destroyed) {
        return 0.0;
    }

    __block double factor = 0.0;
    run_on_main_sync(^{
        factor = host->webview.magnification;
    });
    return factor;
}

} // extern "C"
