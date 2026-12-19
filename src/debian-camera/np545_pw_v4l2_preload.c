// SPDX-License-Identifier: GPL-2.0-only
/*
 * ARM64 preload workaround for Debian 13 pipewire-v4l2 (1.4.2-1).
 *
 * On aarch64, libpw-v4l2.so wraps open*, close, dup, ioctl, mmap*, and munmap
 * via get_fops() -> pthread_once(&initialized, initialize) -> pw_init() ->
 * libspa-support.so arm_init(), which calls open64("/proc/cpuinfo") and
 * close(fd). Those nested calls re-enter libpw-v4l2.so -> pthread_once() on
 * the same thread and deadlock permanently.
 *
 * Preloading this shim ahead of libpw-v4l2.so tracks per-thread recursion
 * depth across all 14 libpw-v4l2.so interposers: top-level calls forward to
 * libpw-v4l2.so via RTLD_NEXT, while nested calls triggered inside
 * libpw-v4l2.so invoke the Linux aarch64 syscalls directly.
 */

#ifdef _FORTIFY_SOURCE
#undef _FORTIFY_SOURCE
#endif

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include <dlfcn.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdbool.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <unistd.h>

#define NP545_EXPORT __attribute__((visibility("default")))

static __thread int g_fops_depth;

typedef int (*open_fn_t)(const char *, int, ...);
typedef int (*openat_fn_t)(int, const char *, int, ...);
typedef int (*close_fn_t)(int);
typedef int (*dup_fn_t)(int);
typedef int (*ioctl_fn_t)(int, unsigned long, ...);
typedef void *(*mmap_fn_t)(void *, size_t, int, int, int, off_t);
typedef void *(*mmap64_fn_t)(void *, size_t, int, int, int, off64_t);
typedef int (*munmap_fn_t)(void *, size_t);

static inline bool needs_mode(int flags)
{
	return (flags & O_CREAT) || ((flags & O_TMPFILE) == O_TMPFILE);
}

static inline int raw_openat(int dirfd, const char *path, int oflag, mode_t mode)
{
	return (int)syscall(SYS_openat, dirfd, path, oflag, mode);
}

static int dispatch_open(const char *sym, const char *path, int oflag, mode_t mode, int raw_extra_flags)
{
	open_fn_t next_fn;
	int ret;

	if (g_fops_depth > 0)
		return raw_openat(AT_FDCWD, path, oflag | raw_extra_flags, mode);

	g_fops_depth++;
	next_fn = (open_fn_t)dlsym(RTLD_NEXT, sym);
	if (!next_fn)
		ret = raw_openat(AT_FDCWD, path, oflag | raw_extra_flags, mode);
	else if (needs_mode(oflag))
		ret = next_fn(path, oflag, mode);
	else
		ret = next_fn(path, oflag);
	g_fops_depth--;
	return ret;
}

static int dispatch_openat(const char *sym, int dirfd, const char *path, int oflag, mode_t mode, int raw_extra_flags)
{
	openat_fn_t next_fn;
	int ret;

	if (g_fops_depth > 0)
		return raw_openat(dirfd, path, oflag | raw_extra_flags, mode);

	g_fops_depth++;
	next_fn = (openat_fn_t)dlsym(RTLD_NEXT, sym);
	if (!next_fn)
		ret = raw_openat(dirfd, path, oflag | raw_extra_flags, mode);
	else if (needs_mode(oflag))
		ret = next_fn(dirfd, path, oflag, mode);
	else
		ret = next_fn(dirfd, path, oflag);
	g_fops_depth--;
	return ret;
}

NP545_EXPORT int open(const char *path, int oflag, ...)
{
	mode_t mode = 0;

	if (needs_mode(oflag)) {
		va_list ap;
		va_start(ap, oflag);
		mode = (mode_t)va_arg(ap, unsigned int);
		va_end(ap);
	}
	return dispatch_open("open", path, oflag, mode, 0);
}

NP545_EXPORT int __open_2(const char *path, int oflag)
{
	return dispatch_open("open", path, oflag, 0, 0);
}

#ifndef open64
NP545_EXPORT int open64(const char *path, int oflag, ...)
{
	mode_t mode = 0;

	if (needs_mode(oflag)) {
		va_list ap;
		va_start(ap, oflag);
		mode = (mode_t)va_arg(ap, unsigned int);
		va_end(ap);
	}
	return dispatch_open("open64", path, oflag, mode, O_LARGEFILE);
}

NP545_EXPORT int __open64_2(const char *path, int oflag)
{
	return dispatch_open("open64", path, oflag, 0, O_LARGEFILE);
}
#endif

NP545_EXPORT int openat(int dirfd, const char *path, int oflag, ...)
{
	mode_t mode = 0;

	if (needs_mode(oflag)) {
		va_list ap;
		va_start(ap, oflag);
		mode = (mode_t)va_arg(ap, unsigned int);
		va_end(ap);
	}
	return dispatch_openat("openat", dirfd, path, oflag, mode, 0);
}

NP545_EXPORT int __openat_2(int dirfd, const char *path, int oflag)
{
	return dispatch_openat("openat", dirfd, path, oflag, 0, 0);
}

#ifndef openat64
NP545_EXPORT int openat64(int dirfd, const char *path, int oflag, ...)
{
	mode_t mode = 0;

	if (needs_mode(oflag)) {
		va_list ap;
		va_start(ap, oflag);
		mode = (mode_t)va_arg(ap, unsigned int);
		va_end(ap);
	}
	return dispatch_openat("openat64", dirfd, path, oflag, mode, O_LARGEFILE);
}

NP545_EXPORT int __openat64_2(int dirfd, const char *path, int oflag)
{
	return dispatch_openat("openat64", dirfd, path, oflag, 0, O_LARGEFILE);
}
#endif

NP545_EXPORT int close(int fd)
{
	close_fn_t next_fn;
	int ret;

	if (g_fops_depth > 0)
		return (int)syscall(SYS_close, fd);

	g_fops_depth++;
	next_fn = (close_fn_t)dlsym(RTLD_NEXT, "close");
	ret = next_fn ? next_fn(fd) : (int)syscall(SYS_close, fd);
	g_fops_depth--;
	return ret;
}

NP545_EXPORT int dup(int oldfd)
{
	dup_fn_t next_fn;
	int ret;

	if (g_fops_depth > 0)
		return (int)syscall(SYS_dup, oldfd);

	g_fops_depth++;
	next_fn = (dup_fn_t)dlsym(RTLD_NEXT, "dup");
	ret = next_fn ? next_fn(oldfd) : (int)syscall(SYS_dup, oldfd);
	g_fops_depth--;
	return ret;
}

NP545_EXPORT int ioctl(int fd, unsigned long request, ...)
{
	va_list ap;
	void *arg;
	ioctl_fn_t next_fn;
	int ret;

	va_start(ap, request);
	arg = va_arg(ap, void *);
	va_end(ap);

	if (g_fops_depth > 0)
		return (int)syscall(SYS_ioctl, fd, request, arg);

	g_fops_depth++;
	next_fn = (ioctl_fn_t)dlsym(RTLD_NEXT, "ioctl");
	ret = next_fn ? next_fn(fd, request, arg) : (int)syscall(SYS_ioctl, fd, request, arg);
	g_fops_depth--;
	return ret;
}

NP545_EXPORT void *mmap(void *addr, size_t length, int prot, int flags, int fd, off_t offset)
{
	mmap_fn_t next_fn;
	void *ret;

	if (g_fops_depth > 0)
		return (void *)syscall(SYS_mmap, addr, length, prot, flags, fd, offset);

	g_fops_depth++;
	next_fn = (mmap_fn_t)dlsym(RTLD_NEXT, "mmap");
	ret = next_fn ? next_fn(addr, length, prot, flags, fd, offset)
		      : (void *)syscall(SYS_mmap, addr, length, prot, flags, fd, offset);
	g_fops_depth--;
	return ret;
}

#ifndef mmap64
NP545_EXPORT void *mmap64(void *addr, size_t length, int prot, int flags, int fd, off64_t offset)
{
	mmap64_fn_t next_fn;
	void *ret;

	if (g_fops_depth > 0)
		return (void *)syscall(SYS_mmap, addr, length, prot, flags, fd, offset);

	g_fops_depth++;
	next_fn = (mmap64_fn_t)dlsym(RTLD_NEXT, "mmap64");
	ret = next_fn ? next_fn(addr, length, prot, flags, fd, offset)
		      : (void *)syscall(SYS_mmap, addr, length, prot, flags, fd, offset);
	g_fops_depth--;
	return ret;
}
#endif

NP545_EXPORT int munmap(void *addr, size_t length)
{
	munmap_fn_t next_fn;
	int ret;

	if (g_fops_depth > 0)
		return (int)syscall(SYS_munmap, addr, length);

	g_fops_depth++;
	next_fn = (munmap_fn_t)dlsym(RTLD_NEXT, "munmap");
	ret = next_fn ? next_fn(addr, length) : (int)syscall(SYS_munmap, addr, length);
	g_fops_depth--;
	return ret;
}
