// macOS GUI entry point. Keep the bundle process identity for macOS privacy controls.
#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wchar.h>

int main(int argc, char **argv) {
    char exe[PATH_MAX], base[PATH_MAX], lib[PATH_MAX], python[PATH_MAX], script[PATH_MAX];
    uint32_t n = sizeof(exe);
    if (_NSGetExecutablePath(exe, &n) || !realpath(exe, base)) return 1;
    char *end = strrchr(base, '/');
    if (!end) return 1;
    *end = '\0';
    end = strrchr(base, '/');
    if (!end) return 1;
    *end = '\0';
    const char *entry = argc > 1 && strcmp(argv[1], "--mac-check") == 0 ? "mac_check.py" : "app.py";
    if (strlcat(base, "/Resources", sizeof(base)) >= sizeof(base) ||
        snprintf(lib, sizeof(lib), "%s/python/lib/libpython3.11.dylib", base) >= (int)sizeof(lib) ||
        snprintf(python, sizeof(python), "%s/python/bin/python3.11", base) >= (int)sizeof(python) ||
        snprintf(script, sizeof(script), "%s/workshop/%s", base, entry) >= (int)sizeof(script))
        return 1;
    umask(0077);
    unsetenv("PYTHONHOME");
    unsetenv("PYTHONPATH");
    unsetenv("QT_PLUGIN_PATH");
    unsetenv("QT_QPA_PLATFORM_PLUGIN_PATH");
    setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin", 1);
    void *runtime = dlopen(lib, RTLD_NOW | RTLD_GLOBAL);
    if (!runtime) { fprintf(stderr, "%s\n", dlerror()); return 1; }
    int (*run)(int, char **) = dlsym(runtime, "Py_BytesMain");
    wchar_t *(*decode)(const char *, size_t *) = dlsym(runtime, "Py_DecodeLocale");
    void (*set_home)(const wchar_t *) = dlsym(runtime, "Py_SetPythonHome");
    if (!run || !decode || !set_home || strlcat(base, "/python", sizeof(base)) >= sizeof(base)) return 1;
    wchar_t *home = decode(base, NULL);
    if (!home) return 1;
    set_home(home);
    char **args = calloc((size_t)argc + 5, sizeof(*args));
    if (!args) return 1;
    args[0] = python;
    args[1] = "-E";
    args[2] = "-s";
    args[3] = "-B";
    args[4] = script;
    for (int i = 1; i < argc; i++) args[i + 4] = argv[i];
    return run(argc + 4, args);
}
