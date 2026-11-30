#include "native_webview.h"
#include <X11/Xlib.h>
#include <gdk/gdkx.h>
#include <gtk/gtk.h>
#include <gtk/gtkx.h>
#include <webkit2/webkit2.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>

static void check(bool predicate, const char *message) {
    if (!predicate) {
        std::fprintf(stderr, "FAIL: %s\n", message);
        std::exit(1);
    }
}

template <typename Predicate>
static bool wait_for(Predicate predicate, int milliseconds = 8000) {
    const auto deadline = g_get_monotonic_time() + milliseconds * G_TIME_SPAN_MILLISECOND;
    do {
        while (g_main_context_iteration(nullptr, FALSE)) {}
        if (predicate()) return true;
        g_usleep(1000);
    } while (g_get_monotonic_time() < deadline);
    return false;
}

struct State {
    int js = -1;
    int capture = -1;
    bool title = false;
};

static void script(void *user, int, int success, const void *message) {
    auto *state = static_cast<State *>(user);
    state->js = success;
    if (!success) std::printf("script error: %s\n", static_cast<const char *>(message));
}

static void capture(void *user, int, int success, const uint8_t *bytes, size_t size, const void *error) {
    auto *state = static_cast<State *>(user);
    state->capture = success;
    if (success) check(size > 4 && bytes && bytes[0] == 0xff && bytes[1] == 0xd8, "valid JPEG bytes");
    if (!success) std::printf("capture error: %s\n", static_cast<const char *>(error));
}

static void event(void *user, int type, const void *message) {
    if (type == NWV_EVENT_LOAD_PROGRESS) {
        const auto *sample = static_cast<const char *>(message);
        char *end = nullptr;
        const auto value = std::strtol(sample, &end, 10);
        check(end != sample && *end == '\0' && value >= 0 && value <= 100, "progress is within 0–100");
    }
    if (type == NWV_EVENT_TITLE_CHANGED && std::strcmp(static_cast<const char *>(message), "changed while visible") == 0) {
        static_cast<State *>(user)->title = true;
    }
}

static GtkWidget *gtk_plug(uintptr_t xid) {
    gpointer widget = nullptr;
    GdkWindow *window = gdk_x11_window_lookup_for_display(gdk_display_get_default(), xid);
    check(window, "realized GDK window");
    gdk_window_get_user_data(window, &widget);
    check(GTK_IS_PLUG(widget), "realized GtkPlug");
    return GTK_WIDGET(widget);
}

int main(int argc, char **argv) {
    check(argc == 2, "test case required");
    const bool foreign = std::strcmp(argv[1], "foreign") == 0;
    const bool quick = foreign || std::strcmp(argv[1], "plug") == 0;
    auto *host = quick ? nwv_quick_create(nullptr) : nwv_create(nullptr, nullptr);
    check(host, "create browser");
    const auto xid = nwv_get_native_view(host);
    check(xid, "XID available");
    auto *plug = gtk_plug(xid);
    auto *child = gtk_bin_get_child(GTK_BIN(plug));
    check(WEBKIT_IS_WEB_VIEW(child), "WebKit widget");
    auto *history = webkit_web_view_get_back_forward_list(WEBKIT_WEB_VIEW(child));
    g_object_ref(history);
    g_object_ref(plug);
    g_object_ref(child);

    nwv_resize(host, 400, 240);
    Display *display = nullptr;
    Window parent = None;
    if (foreign) {
        display = XOpenDisplay(nullptr);
        check(display, "separate X11 connection");
        parent = XCreateSimpleWindow(display, DefaultRootWindow(display), 0, 0, 400, 240, 0, 0, 0);
        XMapWindow(display, parent);
        XReparentWindow(display, xid, parent, 0, 0);
        XMapWindow(display, xid);
        XSync(display, False);
    }
    nwv_quick_set_visible(host, 1);

    State state;
    nwv_set_event_callback(host, event, &state);
    nwv_set_capture_callback(host, capture, &state);
    check(nwv_set_html(host, "<body style='background:#abc'>hello</body>", nullptr), "load HTML");
    check(wait_for([&] { return !webkit_web_view_is_loading(WEBKIT_WEB_VIEW(child)); }), "finish load");
    check(nwv_quick_eval_js(host, 1, "document.title='changed while visible'; 42", script, &state),
          "queue JavaScript");
    check(wait_for([&] { return state.js == 1 && state.title; }), "JavaScript and dynamic title");
    check(nwv_capture_jpeg(host, 2), "queue visible snapshot");
    check(wait_for([&] { return state.capture >= 0; }), "visible snapshot completion");

    state.capture = state.js = -1;
    check(nwv_quick_eval_js(host, 3, "3", script, &state), "queue JavaScript before destruction");
    check(nwv_capture_jpeg(host, 4), "queue snapshot before destruction");
    if (quick) {
        if (foreign) {
            XDestroyWindow(display, parent);
            XSync(display, False);
            check(wait_for([&] { return nwv_get_native_view(host) == 0; }), "X server destroyed plug's XID");
        } else {
            gtk_widget_destroy(plug);
            check(nwv_get_native_view(host) == 0, "destroyed GtkPlug revoked the XID before finalization");
        }
        check(!nwv_navigate(host, "about:blank"), "navigation rejected after external destruction");
        check(!nwv_capture_jpeg(host, 5), "new capture rejected after external destruction");
        check(!nwv_quick_eval_js(host, 6, "6", script, &state), "new JS rejected after external destruction");
        nwv_resize(host, 400, 240);
        nwv_quick_set_visible(host, 1);
        // GIO may have completed the earlier requests before GTK processed an external X event.
        check(wait_for([&] { return state.js >= 0 && state.capture >= 0; }), "pending requests settled");
        if (!foreign) check(state.js == 0 && state.capture == 0, "pending requests reported lost surface");
    }
    nwv_destroy(host);
    check(!g_signal_handler_find(plug, G_SIGNAL_MATCH_DATA, 0, 0, nullptr, nullptr, host),
          "teardown disconnects plug signals while the widget is still referenced");
    state.capture = state.js = -1;
    g_object_unref(history);
    g_object_unref(child);
    g_object_unref(plug);
    if (display) XCloseDisplay(display);
    check(!wait_for([&] { return state.js >= 0 || state.capture >= 0; }, 400),
          "explicit destruction suppresses pending callbacks");
    std::printf("PASS: %s\n", argv[1]);
}
