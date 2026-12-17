/*
 * gpu-shim, preloaded into every program that uses a GPU (LD_PRELOAD,
 * box.py's `GPU_SHIM`).
 *
 * NVIDIA's CUDA library names each helper thread it starts by writing the
 * name to /proc/self/task/<tid>/comm through fopen, and fails to start,
 * cuInit returning CUDA_ERROR_OPERATING_SYSTEM (304), when that write
 * cannot be opened. A box's /proc is read-only, as isolate mounts it, so
 * without this no program can use CUDA there. The name is only for
 * showing, so this opens /dev/null in its place for exactly that path,
 * opened for writing, and passes every other fopen through as it is. /proc
 * stays read-only: nothing here gives the program a call or a file it did
 * not have.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

static const char TASK[] = "/proc/self/task/";
static const char COMM[] = "/comm";

/* Whether `path` is /proc/self/task/<digits>/comm. */
static int thread_name(const char *path)
{
    if (path == NULL || strncmp(path, TASK, sizeof TASK - 1) != 0)
        return 0;
    const char *at = path + sizeof TASK - 1;
    const char *digits = at;
    while (*at >= '0' && *at <= '9')
        at++;
    return at > digits && strcmp(at, COMM) == 0;
}

static FILE *opened(const char *name, const char *path, const char *mode)
{
    FILE *(*real)(const char *, const char *) =
        (FILE * (*)(const char *, const char *)) dlsym(RTLD_NEXT, name);
    if (real == NULL)
        return NULL;
    if (mode != NULL && mode[0] == 'w' && thread_name(path))
        path = "/dev/null";
    return real(path, mode);
}

FILE *fopen(const char *path, const char *mode)
{
    return opened("fopen", path, mode);
}

FILE *fopen64(const char *path, const char *mode)
{
    return opened("fopen64", path, mode);
}
