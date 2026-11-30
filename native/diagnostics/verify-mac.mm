#include "native_webview.h"
#import <Cocoa/Cocoa.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>

static void check(bool condition, const char *message) {
    if (!condition) {
        std::fprintf(stderr, "FAIL: %s\n", message);
        std::exit(1);
    }
}

template <typename Predicate>
static bool wait_for(Predicate predicate, double seconds = 8.0) {
    NSDate *deadline = [NSDate dateWithTimeIntervalSinceNow:seconds];
    do {
        [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.015]];
        if (predicate()) return true;
    } while (deadline.timeIntervalSinceNow > 0);
    return false;
}

struct State {
    bool loaded = false;
    bool dynamic_title = false;
    unsigned script_replies = 0;
    unsigned capture_replies = 0;
};

static void event(void *user, int type, const void *message) {
    if (type == NWV_EVENT_LOAD_PROGRESS) {
        const auto *sample = static_cast<const char *>(message);
        char *end = nullptr;
        const auto value = std::strtol(sample, &end, 10);
        check(end != sample && *end == '\0' && value >= 0 && value <= 100, "progress is within 0–100");
    }
    auto *state = static_cast<State *>(user);
    if (type == NWV_EVENT_NAVIGATION_FINISHED) state->loaded = true;
    if (type == NWV_EVENT_TITLE_CHANGED && std::strcmp(static_cast<const char *>(message), "updated by script") == 0) {
        state->dynamic_title = true;
    }
}

static void script(void *user, int id, int success, const void *response) {
    static_cast<State *>(user)->script_replies++;
    std::printf("script %d: success=%d result=%s\n", id, success, static_cast<const char *>(response));
    if (id == 1) check(success == 1 && std::strcmp("42", static_cast<const char *>(response)) == 0, "JSON result");
}

static void capture(void *user, int, int, const uint8_t *, size_t, const void *) {
    static_cast<State *>(user)->capture_replies++;
}

int main(int argc, char **argv) {
    @autoreleasepool {
        check(argc == 2, "case required");
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [NSApp finishLaunching];
        if (std::strcmp(argv[1], "parent") == 0) {
            void *detached_host = nullptr;
            __weak NSView *observed_parent = nil;
            @autoreleasepool {
                NSView *parent = [[NSView alloc] initWithFrame:NSMakeRect(0, 0, 400, 240)];
                observed_parent = parent;
                detached_host = nwv_create((__bridge void *)parent, nullptr);
                check(detached_host, "create detached view");
                parent = nil;
            }
            check(wait_for([&] { return observed_parent == nil; }, 1.0),
                  "native browser does not retain the caller's parent view");
            nwv_destroy(detached_host);
            std::puts("PASS: parent");
            return 0;
        }

        NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(200, 200, 400, 240)
            styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
        window.releasedWhenClosed = NO;
        [window makeKeyAndOrderFront:nil];
        auto *host = nwv_create((__bridge void *)window.contentView, nullptr);
        check(host, "create browser");
        nwv_resize(host, 400, 240);
        State state;
        nwv_set_event_callback(host, event, &state);
        nwv_set_capture_callback(host, capture, &state);
        check(nwv_set_html(host, "<title>Initial</title><body>hello</body>", nullptr), "set HTML");
        check(wait_for([&] { return state.loaded; }), "navigation finished");
        check(nwv_quick_eval_js(host, 1, "document.title = 'updated by script'; 42", script, &state), "queue JS");
        check(wait_for([&] { return state.script_replies == 1; }), "completed JS");
        if (std::strcmp(argv[1], "title") == 0) {
            check(wait_for([&] { return state.dynamic_title; }, 2.0), "dynamic title after navigation");
        } else {
            const char *expressions[] = {"NaN", "Infinity", "new Date('2024-01-01T00:00:00Z')"};
            for (auto *expression : expressions) {
                const int id = static_cast<int>(state.script_replies + 1);
                check(nwv_quick_eval_js(host, id, expression, script, &state), "queue JS probe");
                check(wait_for([&] { return state.script_replies == static_cast<unsigned>(id); }), "completed JS probe");
            }
        }
        check(nwv_quick_eval_js(host, 9, "100", script, &state), "queue JS before close");
        check(nwv_capture_jpeg(host, 10), "queue snapshot before close");
        const auto previous_script = state.script_replies;
        nwv_destroy(host);
        [window close];
        check(!wait_for([&] { return state.script_replies != previous_script || state.capture_replies > 0; }, 0.5),
              "pending operations cannot call back after destruction");
        std::printf("PASS: %s\n", argv[1]);
        return 0;
    }
}
