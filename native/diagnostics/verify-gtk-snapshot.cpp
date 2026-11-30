#include "native_webview.h"

#include <X11/Xlib.h>
#include <gdk/gdkx.h>
#include <gtk/gtk.h>
#include <cstdio>
#include <cstdlib>
#include <string_view>

namespace {

constexpr int width = 400;
constexpr int height = 240;

void check(bool condition, const char *message) {
    if (!condition) {
        std::fprintf(stderr, "FAIL: %s\n", message);
        std::exit(1);
    }
}

template <typename Predicate>
void wait_for(Predicate predicate, const char *message) {
    const auto deadline = g_get_monotonic_time() + 8 * G_TIME_SPAN_SECOND;
    while (!predicate()) {
        check(g_get_monotonic_time() < deadline, message);
        while (g_main_context_iteration(nullptr, FALSE)) {}
        g_usleep(1000);
    }
}

struct Results {
    bool loaded = false;
    bool evaluated = false;
    bool captured = false;
    bool matching_pixels = false;
};

void on_event(void *user_data, int type, const void *) {
    if (type == NWV_EVENT_NAVIGATION_FINISHED) {
        static_cast<Results *>(user_data)->loaded = true;
    }
}

void on_script(void *user_data, int, int success, const void *message) {
    check(success, "read JavaScript viewport");
    std::printf("JavaScript viewport: %s\n", static_cast<const char *>(message));
    static_cast<Results *>(user_data)->evaluated = true;
}

void on_snapshot(void *user_data, int, int success, const uint8_t *data, size_t size, const void *error) {
    auto &results = *static_cast<Results *>(user_data);
    results.captured = true;
    if (!success) {
        std::printf("WebKitGTK snapshot error: %s\n", static_cast<const char *>(error));
        return;
    }
    auto *loader = gdk_pixbuf_loader_new_with_type("jpeg", nullptr);
    check(loader != nullptr, "create JPEG decoder");
    check(gdk_pixbuf_loader_write(loader, data, size, nullptr), "decode JPEG");
    check(gdk_pixbuf_loader_close(loader, nullptr), "finish decoding JPEG");
    auto *image = gdk_pixbuf_loader_get_pixbuf(loader);
    const int columns = gdk_pixbuf_get_width(image);
    const int rows = gdk_pixbuf_get_height(image);
    const auto *pixel = gdk_pixbuf_get_pixels(image)
        + rows / 2 * gdk_pixbuf_get_rowstride(image)
        + columns / 2 * gdk_pixbuf_get_n_channels(image);
    std::printf("JPEG %dx%d with center RGB %d,%d,%d\n", columns, rows, pixel[0], pixel[1], pixel[2]);
    results.matching_pixels = columns == width && rows == height
        && std::abs(static_cast<int>(pixel[0]) - 170) <= 5
        && std::abs(static_cast<int>(pixel[1]) - 187) <= 5
        && std::abs(static_cast<int>(pixel[2]) - 204) <= 5;
    g_object_unref(loader);
}

} // namespace

int main(int argc, char **argv) {
    check(argc == 2, "choose mapped or unmapped");
    const std::string_view mode(argv[1]);
    check(mode == "mapped" || mode == "unmapped", "unknown mode");
    const bool map_xid = mode == "mapped";
    auto *host = nwv_quick_create(nullptr);
    check(host != nullptr, "create initially hidden GtkPlug");
    const auto xid = nwv_get_native_view(host);
    check(xid != 0, "obtain GtkPlug XID");

    auto *display = XOpenDisplay(nullptr);
    check(display != nullptr, "open separate embedder X11 connection");
    const auto parent = XCreateSimpleWindow(display, DefaultRootWindow(display), 96, 72, width, height, 0, 0, 0);
    nwv_resize(host, width, height);
    XMapWindow(display, parent);
    XReparentWindow(display, xid, parent, 0, 0);
    if (map_xid) {
        XMapWindow(display, xid);
    }
    XSync(display, False);
    nwv_quick_set_visible(host, 1);

    Results results;
    nwv_set_event_callback(host, on_event, &results);
    nwv_set_capture_callback(host, on_snapshot, &results);
    check(nwv_set_html(host, "<body style='background:#abc'>hello</body>", nullptr), "load local HTML");
    wait_for([&] { return results.loaded; }, "finish navigation");
    check(nwv_quick_eval_js(host, 1, "[innerWidth, innerHeight]", on_script, &results), "queue JavaScript");
    wait_for([&] { return results.evaluated; }, "get JavaScript result");

    XWindowAttributes geometry {};
    check(XGetWindowAttributes(display, xid, &geometry), "get server geometry");
    auto *window = gdk_x11_window_lookup_for_display(gdk_display_get_default(), xid);
    gpointer plug = nullptr;
    gdk_window_get_user_data(window, &plug);
    auto *child = gtk_bin_get_child(GTK_BIN(plug));
    std::printf("%s: X11 map_state=%d native=%dx%d GTK=%dx%d\n", argv[1], geometry.map_state,
        geometry.width, geometry.height, gtk_widget_get_allocated_width(child), gtk_widget_get_allocated_height(child));
    check(geometry.map_state == (map_xid ? IsViewable : IsUnmapped), "X11 mapping state matches the scenario");
    check(nwv_capture_jpeg(host, 2), "queue first JPEG snapshot");
    wait_for([&] { return results.captured; }, "get snapshot result");
    check(results.matching_pixels == map_xid, "only the mapped plug produced the expected snapshot");

    nwv_destroy(host);
    XDestroyWindow(display, parent);
    XCloseDisplay(display);
}
