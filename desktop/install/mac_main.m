#import <Foundation/Foundation.h>
#include <dlfcn.h>
#include <stdio.h>

// Keep the native application bundle as the running process so macOS can
// associate its menu bar item with the installed application.
int main(void) {
    @autoreleasepool {
        NSURL *bundle = [[[NSBundle mainBundle] bundleURL] URLByResolvingSymlinksInPath];
        NSURL *runtime = [[bundle URLByDeletingLastPathComponent] URLByAppendingPathComponent:@"python"];
        NSURL *library = [runtime URLByAppendingPathComponent:@"lib/libpython3.12.dylib"];
        void *python = dlopen(library.fileSystemRepresentation, RTLD_NOW | RTLD_GLOBAL);
        if (!python) { fprintf(stderr, "%s\n", dlerror()); return 1; }
        int (*run)(int, char **) = dlsym(python, "Py_BytesMain");
        if (!run) { fprintf(stderr, "%s\n", dlerror()); return 1; }
        NSURL *interpreter = [runtime URLByAppendingPathComponent:@"bin/python3"];
        char *args[] = {(char *)interpreter.fileSystemRepresentation, "-I", "-B", "-m", "toposync_desktop.app", NULL};
        return run(5, args);
    }
}
