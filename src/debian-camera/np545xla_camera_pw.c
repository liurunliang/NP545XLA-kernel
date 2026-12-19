// SPDX-License-Identifier: GPL-2.0-only
/*
 * NP545XLA on-demand PipeWire camera provider (np545xla-camera-pw).
 *
 * Exposes a permanent PipeWire Video/Source (media.role=Camera) node so
 * xdg-desktop-portal, Firefox WebRTC, Chromium WebRTC, GStreamer pipewiresrc,
 * and pw-v4l2 always discover the internal 720p HD Camera while GPIO166 stays
 * powered OFF (0 mW) during idle and across s2idle sleep-charging cycles.
 *
 * Only when a PipeWire client transitions the node to STREAMING does this
 * daemon acquire a kernel lease on /dev/np545-camera-power (GPIO166 -> 1),
 * wait for Chicony 04f2:b72f enumeration, capture native MJPEG via V4L2 MMAP,
 * and decode via SIMD libturbojpeg into shared MemFd PipeWire video buffers.
 */

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <pipewire/pipewire.h>
#include <spa/buffer/meta.h>
#include <spa/param/video/format-utils.h>
#include <spa/pod/builder.h>
#include <turbojpeg.h>

#define PWR_DEV_PATH "/dev/np545-camera-power"
#define TARGET_VID   "04f2"
#define TARGET_PID   "b72f"
#define NUM_V4L2_BUFS 4

struct res_mode {
	uint32_t w;
	uint32_t h;
};

static const struct res_mode SUPPORTED_MODES[] = {
	{ 1280, 720 },
	{  960, 540 },
	{  848, 480 },
	{  640, 480 },
	{  640, 360 },
	{  320, 240 },
};

struct v4l2_mmap_buf {
	void *start;
	size_t length;
};

struct cam_daemon {
	struct pw_main_loop *loop;
	struct pw_context *context;
	struct pw_core *core;
	struct pw_stream *stream;
	struct spa_source *timer;

	struct spa_video_info_raw fmt;
	uint32_t width;
	uint32_t height;
	uint32_t fps_num;
	uint32_t fps_den;
	uint32_t stride;
	uint32_t frame_size;
	bool format_valid;
	bool streaming;
	uint64_t pw_seq;

	pthread_mutex_t frame_lock;
	uint8_t *frame_buf;
	size_t frame_buf_cap;
	bool has_real_frame;

	pthread_t worker;
	bool worker_running;
	volatile sig_atomic_t worker_stop;
	uint32_t worker_w;
	uint32_t worker_h;
	uint32_t worker_fps_num;
	uint32_t worker_fps_den;
	uint32_t worker_fmt;
};

static struct cam_daemon *g_daemon;

static int xioctl(int fd, unsigned long req, void *arg)
{
	int r;

	do {
		r = ioctl(fd, req, arg);
	} while (r == -1 && errno == EINTR);
	return r;
}

static void fill_neutral_frame(uint8_t *buf, uint32_t fmt, uint32_t w, uint32_t h)
{
	if (!buf || w == 0 || h == 0)
		return;
	if (fmt == SPA_VIDEO_FORMAT_I420) {
		size_t y_sz = (size_t)w * h;
		size_t uv_sz = y_sz / 4;

		memset(buf, 16, y_sz);
		memset(buf + y_sz, 128, uv_sz * 2);
	} else if (fmt == SPA_VIDEO_FORMAT_YUY2) {
		size_t pixels = (size_t)w * h;

		for (size_t i = 0; i < pixels * 2; i += 2) {
			buf[i] = 16;
			buf[i + 1] = 128;
		}
	} else {
		memset(buf, 0, (size_t)w * h * 2);
	}
}

static bool read_trimmed_file(const char *path, char *out, size_t out_sz)
{
	int fd = open(path, O_RDONLY | O_CLOEXEC);
	ssize_t n;

	if (fd < 0)
		return false;
	n = read(fd, out, out_sz - 1);
	close(fd);
	if (n <= 0)
		return false;
	out[n] = '\0';
	while (n > 0 && (out[n - 1] == '\n' || out[n - 1] == '\r' || out[n - 1] == ' '))
		out[--n] = '\0';
	return true;
}

static bool sysfs_matches_chicony(const char *video_name)
{
	char link_path[300];
	char resolved[PATH_MAX];
	char dir[PATH_MAX];
	char vid[32], pid[32];

	snprintf(link_path, sizeof(link_path), "/sys/class/video4linux/%s", video_name);
	if (!realpath(link_path, resolved))
		return false;
	snprintf(dir, sizeof(dir), "%s", resolved);

	for (int depth = 0; depth < 8; depth++) {
		char vid_path[PATH_MAX + 32];
		char pid_path[PATH_MAX + 32];
		char *slash;

		snprintf(vid_path, sizeof(vid_path), "%s/idVendor", dir);
		snprintf(pid_path, sizeof(pid_path), "%s/idProduct", dir);
		if (read_trimmed_file(vid_path, vid, sizeof(vid)) &&
		    read_trimmed_file(pid_path, pid, sizeof(pid))) {
			return strcmp(vid, TARGET_VID) == 0 && strcmp(pid, TARGET_PID) == 0;
		}
		slash = strrchr(dir, '/');
		if (!slash || slash == dir)
			break;
		*slash = '\0';
	}
	return false;
}

static bool find_chicony_v4l2_node(char *out_dev, size_t out_sz)
{
	DIR *d = opendir("/sys/class/video4linux");
	struct dirent *ent;

	if (!d)
		return false;

	while ((ent = readdir(d)) != NULL) {
		char dev_path[300];
		struct v4l2_capability cap;
		uint32_t caps;
		int fd;

		if (strncmp(ent->d_name, "video", 5) != 0)
			continue;
		if (!sysfs_matches_chicony(ent->d_name))
			continue;

		snprintf(dev_path, sizeof(dev_path), "/dev/%s", ent->d_name);
		fd = open(dev_path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
		if (fd < 0)
			continue;
		memset(&cap, 0, sizeof(cap));
		if (xioctl(fd, VIDIOC_QUERYCAP, &cap) == 0) {
			caps = (cap.capabilities & V4L2_CAP_DEVICE_CAPS)
				? cap.device_caps : cap.capabilities;
			if (caps & V4L2_CAP_VIDEO_CAPTURE) {
				close(fd);
				closedir(d);
				snprintf(out_dev, out_sz, "%s", dev_path);
				return true;
			}
		}
		close(fd);
	}

	closedir(d);
	return false;
}

static void convert_yuv_to_target(uint8_t *dst, uint32_t target_fmt,
				  uint32_t w, uint32_t h, int subsamp,
				  const uint8_t *y_p, int y_stride,
				  const uint8_t *u_p, int u_stride,
				  const uint8_t *v_p, int v_stride)
{
	if (target_fmt == SPA_VIDEO_FORMAT_I420) {
		uint8_t *dy = dst;
		uint8_t *du = dst + (size_t)w * h;
		uint8_t *dv = du + ((size_t)w * h) / 4;
		uint32_t cw = w / 2;
		uint32_t ch = h / 2;

		for (uint32_t y = 0; y < h; y++)
			memcpy(dy + (size_t)y * w, y_p + (size_t)y * y_stride, w);

		if (subsamp == TJSAMP_420) {
			for (uint32_t y = 0; y < ch; y++) {
				memcpy(du + (size_t)y * cw, u_p + (size_t)y * u_stride, cw);
				memcpy(dv + (size_t)y * cw, v_p + (size_t)y * v_stride, cw);
			}
		} else if (subsamp == TJSAMP_422) {
			for (uint32_t y = 0; y < ch; y++) {
				const uint8_t *u0 = u_p + (size_t)(2 * y) * u_stride;
				const uint8_t *u1 = u_p + (size_t)(2 * y + 1) * u_stride;
				const uint8_t *v0 = v_p + (size_t)(2 * y) * v_stride;
				const uint8_t *v1 = v_p + (size_t)(2 * y + 1) * v_stride;
				uint8_t *out_u = du + (size_t)y * cw;
				uint8_t *out_v = dv + (size_t)y * cw;

				for (uint32_t x = 0; x < cw; x++) {
					out_u[x] = (uint8_t)(((unsigned)u0[x] + (unsigned)u1[x] + 1U) >> 1);
					out_v[x] = (uint8_t)(((unsigned)v0[x] + (unsigned)v1[x] + 1U) >> 1);
				}
			}
		} else if (subsamp == TJSAMP_444) {
			for (uint32_t y = 0; y < ch; y++) {
				const uint8_t *u0 = u_p + (size_t)(2 * y) * u_stride;
				const uint8_t *v0 = v_p + (size_t)(2 * y) * v_stride;
				uint8_t *out_u = du + (size_t)y * cw;
				uint8_t *out_v = dv + (size_t)y * cw;

				for (uint32_t x = 0; x < cw; x++) {
					out_u[x] = u0[2 * x];
					out_v[x] = v0[2 * x];
				}
			}
		} else {
			memset(du, 128, (size_t)cw * ch);
			memset(dv, 128, (size_t)cw * ch);
		}
	} else if (target_fmt == SPA_VIDEO_FORMAT_YUY2) {
		uint32_t cw = w / 2;

		for (uint32_t y = 0; y < h; y++) {
			const uint8_t *yr = y_p + (size_t)y * y_stride;
			uint32_t cy = (subsamp == TJSAMP_420) ? (y / 2) : y;
			const uint8_t *ur = u_p ? (u_p + (size_t)cy * u_stride) : NULL;
			const uint8_t *vr = v_p ? (v_p + (size_t)cy * v_stride) : NULL;
			uint8_t *out = dst + (size_t)y * w * 2;

			for (uint32_t x = 0; x < cw; x++) {
				uint32_t cx = (subsamp == TJSAMP_444) ? (2 * x) : x;
				out[4 * x + 0] = yr[2 * x];
				out[4 * x + 1] = ur ? ur[cx] : 128;
				out[4 * x + 2] = yr[2 * x + 1];
				out[4 * x + 3] = vr ? vr[cx] : 128;
			}
		}
	}
}

static void *capture_worker_fn(void *arg)
{
	struct cam_daemon *d = arg;
	uint32_t w = d->worker_w;
	uint32_t h = d->worker_h;
	uint32_t fps_num = d->worker_fps_num ? d->worker_fps_num : 30;
	uint32_t fps_den = d->worker_fps_den ? d->worker_fps_den : 1;
	uint32_t target_fmt = d->worker_fmt;

	int pwr_fd = -1;
	int v4l2_fd = -1;
	char dev_path[300] = { 0 };
	struct v4l2_mmap_buf bufs[NUM_V4L2_BUFS] = { { 0 } };
	unsigned int n_bufs = 0;
	bool streaming_on = false;
	tjhandle tj = NULL;
	uint8_t *plane_buf[3] = { NULL, NULL, NULL };
	size_t plane_cap[3] = { 0, 0, 0 };
	uint8_t *local_out = NULL;
	size_t local_out_sz = (target_fmt == SPA_VIDEO_FORMAT_I420)
		? ((size_t)w * h * 3 / 2) : ((size_t)w * h * 2);

	/* 1. Acquire kernel GPIO166 power lease (auto-released on close/exit) */
	pwr_fd = open(PWR_DEV_PATH, O_RDWR | O_CLOEXEC);
	if (pwr_fd >= 0) {
		const char *cmd = "acquire\n";
		ssize_t wr = write(pwr_fd, cmd, strlen(cmd));

		if (wr < 0) {
			fprintf(stderr, "np545xla-camera-pw: power lease acquire failed: %s\n",
				strerror(errno));
			goto cleanup;
		}
	}

	/* 2. Wait up to 4.0 s for Chicony 04f2:b72f USB enumeration + udev */
	for (int attempt = 0; attempt < 80 && !d->worker_stop; attempt++) {
		if (find_chicony_v4l2_node(dev_path, sizeof(dev_path)))
			break;
		usleep(50000);
	}
	if (d->worker_stop || !dev_path[0]) {
		if (!d->worker_stop)
			fprintf(stderr, "np545xla-camera-pw: timed out waiting for 04f2:b72f V4L2 node\n");
		goto cleanup;
	}

	/* 3. Open and configure V4L2 MJPEG capture */
	v4l2_fd = open(dev_path, O_RDWR | O_NONBLOCK | O_CLOEXEC);
	if (v4l2_fd < 0) {
		fprintf(stderr, "np545xla-camera-pw: open(%s) failed: %s\n",
			dev_path, strerror(errno));
		goto cleanup;
	}

	struct v4l2_format vfmt;
	memset(&vfmt, 0, sizeof(vfmt));
	vfmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	vfmt.fmt.pix.width = w;
	vfmt.fmt.pix.height = h;
	vfmt.fmt.pix.pixelformat = V4L2_PIX_FMT_MJPEG;
	vfmt.fmt.pix.field = V4L2_FIELD_NONE;
	if (xioctl(v4l2_fd, VIDIOC_S_FMT, &vfmt) < 0) {
		fprintf(stderr, "np545xla-camera-pw: VIDIOC_S_FMT(%ux%u MJPG) failed: %s\n",
			w, h, strerror(errno));
		goto cleanup;
	}

	struct v4l2_streamparm sparm;
	memset(&sparm, 0, sizeof(sparm));
	sparm.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	sparm.parm.capture.timeperframe.numerator = fps_den;
	sparm.parm.capture.timeperframe.denominator = fps_num;
	(void)xioctl(v4l2_fd, VIDIOC_S_PARM, &sparm);

	struct v4l2_requestbuffers req;
	memset(&req, 0, sizeof(req));
	req.count = NUM_V4L2_BUFS;
	req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	req.memory = V4L2_MEMORY_MMAP;
	if (xioctl(v4l2_fd, VIDIOC_REQBUFS, &req) < 0 || req.count < 2) {
		fprintf(stderr, "np545xla-camera-pw: VIDIOC_REQBUFS failed: %s\n", strerror(errno));
		goto cleanup;
	}
	n_bufs = req.count > NUM_V4L2_BUFS ? NUM_V4L2_BUFS : req.count;

	for (unsigned int i = 0; i < n_bufs; i++) {
		struct v4l2_buffer vb;

		memset(&vb, 0, sizeof(vb));
		vb.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		vb.memory = V4L2_MEMORY_MMAP;
		vb.index = i;
		if (xioctl(v4l2_fd, VIDIOC_QUERYBUF, &vb) < 0)
			goto cleanup;
		bufs[i].length = vb.length;
		bufs[i].start = mmap(NULL, vb.length, PROT_READ | PROT_WRITE,
				     MAP_SHARED, v4l2_fd, vb.m.offset);
		if (bufs[i].start == MAP_FAILED) {
			bufs[i].start = NULL;
			goto cleanup;
		}
		if (xioctl(v4l2_fd, VIDIOC_QBUF, &vb) < 0)
			goto cleanup;
	}

	enum v4l2_buf_type btype = V4L2_BUF_TYPE_VIDEO_CAPTURE;
	if (xioctl(v4l2_fd, VIDIOC_STREAMON, &btype) < 0) {
		fprintf(stderr, "np545xla-camera-pw: VIDIOC_STREAMON failed: %s\n", strerror(errno));
		goto cleanup;
	}
	streaming_on = true;

	tj = tjInitDecompress();
	local_out = malloc(local_out_sz);
	if (!tj || !local_out)
		goto cleanup;

	fprintf(stderr, "np545xla-camera-pw: streaming %s %ux%u@%u/%u -> PipeWire\n",
		dev_path, vfmt.fmt.pix.width, vfmt.fmt.pix.height, fps_num, fps_den);

	/* 4. Capture & SIMD decode loop */
	while (!d->worker_stop) {
		struct pollfd pfd = { .fd = v4l2_fd, .events = POLLIN };
		int pr = poll(&pfd, 1, 100);

		if (pr < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (pr == 0 || !(pfd.revents & POLLIN))
			continue;

		struct v4l2_buffer vb;
		memset(&vb, 0, sizeof(vb));
		vb.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		vb.memory = V4L2_MEMORY_MMAP;
		if (xioctl(v4l2_fd, VIDIOC_DQBUF, &vb) < 0) {
			if (errno == EAGAIN)
				continue;
			break;
		}

		if (vb.index < n_bufs && vb.bytesused > 64 && !(vb.flags & V4L2_BUF_FLAG_ERROR)) {
			const uint8_t *jpg = bufs[vb.index].start;
			int jw = 0, jh = 0, subsamp = -1, cs = -1;

			if (tjDecompressHeader3(tj, jpg, vb.bytesused, &jw, &jh, &subsamp, &cs) == 0 &&
			    jw == (int)w && jh == (int)h &&
			    (subsamp == TJSAMP_422 || subsamp == TJSAMP_420 ||
			     subsamp == TJSAMP_444 || subsamp == TJSAMP_GRAY)) {
				int n_planes = (subsamp == TJSAMP_GRAY) ? 1 : 3;
				int strides[3] = { 0, 0, 0 };
				bool alloc_ok = true;

				for (int p = 0; p < n_planes; p++) {
					int pw_p = tjPlaneWidth(p, jw, subsamp);
					unsigned long psz = tjPlaneSizeYUV(p, jw, pw_p, jh, subsamp);

					if (pw_p <= 0 || psz == (unsigned long)-1) {
						alloc_ok = false;
						break;
					}
					strides[p] = pw_p;
					if (plane_cap[p] < psz) {
						uint8_t *nb = realloc(plane_buf[p], psz);
						if (!nb) {
							alloc_ok = false;
							break;
						}
						plane_buf[p] = nb;
						plane_cap[p] = psz;
					}
				}

				if (alloc_ok &&
				    tjDecompressToYUVPlanes(tj, jpg, vb.bytesused,
							    plane_buf, jw, strides, jh,
							    TJFLAG_FASTDCT) == 0) {
					convert_yuv_to_target(local_out, target_fmt, w, h, subsamp,
							      plane_buf[0], strides[0],
							      n_planes > 1 ? plane_buf[1] : NULL, strides[1],
							      n_planes > 2 ? plane_buf[2] : NULL, strides[2]);

					pthread_mutex_lock(&d->frame_lock);
					if (d->frame_buf && d->frame_buf_cap >= local_out_sz &&
					    d->width == w && d->height == h &&
					    d->fmt.format == target_fmt) {
						memcpy(d->frame_buf, local_out, local_out_sz);
						d->has_real_frame = true;
					}
					pthread_mutex_unlock(&d->frame_lock);
				}
			}
		}

		if (xioctl(v4l2_fd, VIDIOC_QBUF, &vb) < 0)
			break;
	}

cleanup:
	if (streaming_on && v4l2_fd >= 0) {
		enum v4l2_buf_type bt = V4L2_BUF_TYPE_VIDEO_CAPTURE;
		(void)xioctl(v4l2_fd, VIDIOC_STREAMOFF, &bt);
	}
	for (unsigned int i = 0; i < n_bufs; i++) {
		if (bufs[i].start)
			munmap(bufs[i].start, bufs[i].length);
	}
	if (v4l2_fd >= 0)
		close(v4l2_fd);
	if (tj)
		tjDestroy(tj);
	for (int p = 0; p < 3; p++)
		free(plane_buf[p]);
	free(local_out);
	if (pwr_fd >= 0)
		close(pwr_fd);

	fprintf(stderr, "np545xla-camera-pw: capture stopped, power lease released\n");
	return NULL;
}

static void stop_worker(struct cam_daemon *d)
{
	if (!d->worker_running)
		return;
	d->worker_stop = 1;
	pthread_join(d->worker, NULL);
	d->worker_running = false;
	d->worker_stop = 0;

	pthread_mutex_lock(&d->frame_lock);
	d->has_real_frame = false;
	if (d->frame_buf && d->format_valid)
		fill_neutral_frame(d->frame_buf, d->fmt.format, d->width, d->height);
	pthread_mutex_unlock(&d->frame_lock);
}

static void start_worker(struct cam_daemon *d)
{
	if (d->worker_running || !d->format_valid)
		return;
	d->worker_stop = 0;
	d->worker_w = d->width;
	d->worker_h = d->height;
	d->worker_fps_num = d->fps_num ? d->fps_num : 30;
	d->worker_fps_den = d->fps_den ? d->fps_den : 1;
	d->worker_fmt = d->fmt.format;
	if (pthread_create(&d->worker, NULL, capture_worker_fn, d) == 0)
		d->worker_running = true;
}

static void update_timer(struct cam_daemon *d, bool enable)
{
	struct timespec val = { 0, 0 };
	struct timespec itv = { 0, 0 };

	if (!d->timer)
		return;
	if (enable) {
		uint32_t num = d->fps_num ? d->fps_num : 30;
		uint32_t den = d->fps_den ? d->fps_den : 1;
		uint64_t period_ns = (1000000000ULL * den) / num;

		if (period_ns < 10000000ULL)
			period_ns = 33333333ULL;
		val.tv_sec = 0;
		val.tv_nsec = 1000000L; /* immediate first frame */
		itv.tv_sec = (time_t)(period_ns / 1000000000ULL);
		itv.tv_nsec = (long)(period_ns % 1000000000ULL);
		pw_loop_update_timer(pw_main_loop_get_loop(d->loop),
				     d->timer, &val, &itv, false);
	} else {
		pw_loop_update_timer(pw_main_loop_get_loop(d->loop),
				     d->timer, NULL, NULL, false);
	}
}

static void on_timer(void *userdata, uint64_t expirations)
{
	struct cam_daemon *d = userdata;

	(void)expirations;
	if (!d->streaming)
		return;
	if (pw_stream_is_driving(d->stream))
		pw_stream_trigger_process(d->stream);
}

static void on_process(void *userdata)
{
	struct cam_daemon *d = userdata;
	struct pw_buffer *b;
	struct spa_buffer *buf;
	struct spa_data *data;
	struct spa_meta_header *h;

	if (!d->format_valid)
		return;

	b = pw_stream_dequeue_buffer(d->stream);
	if (!b)
		return;

	buf = b->buffer;
	data = &buf->datas[0];
	if (!data->data) {
		pw_stream_queue_buffer(d->stream, b);
		return;
	}

	uint32_t copy_sz = d->frame_size;
	if (copy_sz > data->maxsize)
		copy_sz = data->maxsize;

	pthread_mutex_lock(&d->frame_lock);
	if (d->frame_buf && d->frame_buf_cap >= copy_sz)
		memcpy(data->data, d->frame_buf, copy_sz);
	else
		memset(data->data, 0, copy_sz);
	pthread_mutex_unlock(&d->frame_lock);

	data->chunk->offset = 0;
	data->chunk->size = copy_sz;
	data->chunk->stride = (int32_t)d->stride;
	data->chunk->flags = 0;

	h = spa_buffer_find_meta_data(buf, SPA_META_Header, sizeof(*h));
	if (h) {
		h->pts = -1;
		h->dts_offset = 0;
		h->seq = d->pw_seq++;
		h->flags = 0;
	}

	pw_stream_queue_buffer(d->stream, b);
}

static void on_param_changed(void *userdata, uint32_t id, const struct spa_pod *param)
{
	struct cam_daemon *d = userdata;
	uint8_t buffer[1024];
	struct spa_pod_builder b = SPA_POD_BUILDER_INIT(buffer, sizeof(buffer));
	const struct spa_pod *params[2];

	if (id != SPA_PARAM_Format)
		return;
	if (!param) {
		stop_worker(d);
		pthread_mutex_lock(&d->frame_lock);
		d->format_valid = false;
		d->has_real_frame = false;
		pthread_mutex_unlock(&d->frame_lock);
		return;
	}

	if (spa_format_video_raw_parse(param, &d->fmt) < 0)
		return;

	if (d->fmt.format != SPA_VIDEO_FORMAT_I420 &&
	    d->fmt.format != SPA_VIDEO_FORMAT_YUY2)
		return;

	bool changed = (!d->format_valid ||
			d->width != d->fmt.size.width ||
			d->height != d->fmt.size.height ||
			d->fps_num != (d->fmt.framerate.num ? d->fmt.framerate.num : 30) ||
			d->fps_den != (d->fmt.framerate.denom ? d->fmt.framerate.denom : 1));

	if (changed && d->worker_running)
		stop_worker(d);

	d->width = d->fmt.size.width;
	d->height = d->fmt.size.height;
	d->fps_num = d->fmt.framerate.num ? d->fmt.framerate.num : 30;
	d->fps_den = d->fmt.framerate.denom ? d->fmt.framerate.denom : 1;

	if (d->fmt.format == SPA_VIDEO_FORMAT_I420) {
		d->stride = d->width;
		d->frame_size = (d->width * d->height * 3) / 2;
	} else {
		d->stride = d->width * 2;
		d->frame_size = d->stride * d->height;
	}

	pthread_mutex_lock(&d->frame_lock);
	if (d->frame_buf_cap < d->frame_size) {
		uint8_t *nb = realloc(d->frame_buf, d->frame_size);
		if (nb) {
			d->frame_buf = nb;
			d->frame_buf_cap = d->frame_size;
		}
	}
	if (d->frame_buf && d->frame_buf_cap >= d->frame_size) {
		fill_neutral_frame(d->frame_buf, d->fmt.format, d->width, d->height);
		d->has_real_frame = false;
		d->format_valid = true;
	}
	pthread_mutex_unlock(&d->frame_lock);

	params[0] = spa_pod_builder_add_object(
		&b,
		SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers,
		SPA_PARAM_BUFFERS_buffers, SPA_POD_CHOICE_RANGE_Int(4, 2, 16),
		SPA_PARAM_BUFFERS_blocks,  SPA_POD_Int(1),
		SPA_PARAM_BUFFERS_size,    SPA_POD_Int((int32_t)d->frame_size),
		SPA_PARAM_BUFFERS_stride,  SPA_POD_Int((int32_t)d->stride),
		SPA_PARAM_BUFFERS_dataType, SPA_POD_CHOICE_FLAGS_Int(
			1 << SPA_DATA_MemFd));

	params[1] = spa_pod_builder_add_object(
		&b,
		SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,
		SPA_PARAM_META_type, SPA_POD_Id(SPA_META_Header),
		SPA_PARAM_META_size, SPA_POD_Int((int32_t)sizeof(struct spa_meta_header)));

	pw_stream_update_params(d->stream, params, 2);

	if (d->streaming) {
		update_timer(d, true);
		start_worker(d);
	}
}

static void on_state_changed(void *userdata, enum pw_stream_state old,
			     enum pw_stream_state state, const char *error)
{
	struct cam_daemon *d = userdata;

	fprintf(stderr, "np545xla-camera-pw: stream state %s -> %s%s%s\n",
		pw_stream_state_as_string(old),
		pw_stream_state_as_string(state),
		error ? " err=" : "", error ? error : "");

	if (state == PW_STREAM_STATE_STREAMING) {
		d->streaming = true;
		update_timer(d, true);
		start_worker(d);
	} else {
		d->streaming = false;
		update_timer(d, false);
		stop_worker(d);
	}
}

static const struct pw_stream_events stream_events = {
	PW_VERSION_STREAM_EVENTS,
	.state_changed = on_state_changed,
	.param_changed = on_param_changed,
	.process = on_process,
};

static void on_signal(void *userdata, int signal_number)
{
	struct cam_daemon *d = userdata;

	(void)signal_number;
	pw_main_loop_quit(d->loop);
}

int main(int argc, char *argv[])
{
	struct cam_daemon d;
	struct pw_properties *props;
	uint8_t pod_buf[8192];
	struct spa_pod_builder b = SPA_POD_BUILDER_INIT(pod_buf, sizeof(pod_buf));
	const struct spa_pod *params[(sizeof(SUPPORTED_MODES) / sizeof(SUPPORTED_MODES[0])) * 2];
	size_t n_modes = sizeof(SUPPORTED_MODES) / sizeof(SUPPORTED_MODES[0]);
	size_t n_params = 0;
	int ret;

	memset(&d, 0, sizeof(d));
	pthread_mutex_init(&d.frame_lock, NULL);
	g_daemon = &d;

	pw_init(&argc, &argv);

	d.loop = pw_main_loop_new(NULL);
	if (!d.loop) {
		fprintf(stderr, "np545xla-camera-pw: pw_main_loop_new failed\n");
		return 1;
	}

	pw_loop_add_signal(pw_main_loop_get_loop(d.loop), SIGINT, on_signal, &d);
	pw_loop_add_signal(pw_main_loop_get_loop(d.loop), SIGTERM, on_signal, &d);
	d.timer = pw_loop_add_timer(pw_main_loop_get_loop(d.loop), on_timer, &d);

	props = pw_properties_new(
		PW_KEY_MEDIA_TYPE, "Video",
		PW_KEY_MEDIA_CATEGORY, "Source",
		PW_KEY_MEDIA_CLASS, "Video/Source",
		PW_KEY_MEDIA_ROLE, "Camera",
		PW_KEY_NODE_NAME, "np545xla_internal_camera",
		PW_KEY_NODE_NICK, "720p HD Camera",
		PW_KEY_NODE_DESCRIPTION, "Built-in 720p HD Camera",
		PW_KEY_DEVICE_VENDOR_ID, "1266",
		PW_KEY_DEVICE_PRODUCT_ID, "46895",
		PW_KEY_NODE_PAUSE_ON_IDLE, "true",
		NULL);

	d.context = pw_context_new(pw_main_loop_get_loop(d.loop), NULL, 0);
	if (!d.context) {
		fprintf(stderr, "np545xla-camera-pw: pw_context_new failed\n");
		pw_main_loop_destroy(d.loop);
		return 1;
	}
	d.core = pw_context_connect(d.context, NULL, 0);
	if (!d.core) {
		fprintf(stderr, "np545xla-camera-pw: pw_context_connect failed\n");
		pw_context_destroy(d.context);
		pw_main_loop_destroy(d.loop);
		return 1;
	}

	d.stream = pw_stream_new(
		d.core,
		"np545xla-camera-pw",
		props);
	if (!d.stream) {
		fprintf(stderr, "np545xla-camera-pw: pw_stream_new failed\n");
		pw_core_disconnect(d.core);
		pw_context_destroy(d.context);
		pw_main_loop_destroy(d.loop);
		return 1;
	}
	static struct spa_hook stream_listener;
	pw_stream_add_listener(d.stream, &stream_listener, &stream_events, &d);

	for (size_t i = 0; i < n_modes; i++) {
		struct spa_rectangle sz = SPA_RECTANGLE(SUPPORTED_MODES[i].w, SUPPORTED_MODES[i].h);
		struct spa_fraction fps30 = SPA_FRACTION(30, 1);
		struct spa_fraction fps15 = SPA_FRACTION(15, 1);
		static const uint32_t fmts[2] = {
			SPA_VIDEO_FORMAT_I420,
			SPA_VIDEO_FORMAT_YUY2,
		};

		/* Emit one SPA_CHOICE_None EnumFormat per pixel format (required by libwebrtc). */
		for (size_t f = 0; f < 2; f++) {
			params[n_params++] = spa_pod_builder_add_object(
				&b,
				SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat,
				SPA_FORMAT_mediaType,      SPA_POD_Id(SPA_MEDIA_TYPE_video),
				SPA_FORMAT_mediaSubtype,   SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
				SPA_FORMAT_VIDEO_format,   SPA_POD_Id(fmts[f]),
				SPA_FORMAT_VIDEO_size,     SPA_POD_Rectangle(&sz),
				SPA_FORMAT_VIDEO_framerate, SPA_POD_CHOICE_ENUM_Fraction(3,
					&fps30, &fps30, &fps15));
		}
	}

	ret = pw_stream_connect(
		d.stream,
		PW_DIRECTION_OUTPUT,
		PW_ID_ANY,
		PW_STREAM_FLAG_DRIVER |
		PW_STREAM_FLAG_MAP_BUFFERS,
		params, (uint32_t)n_params);
	if (ret < 0) {
		fprintf(stderr, "np545xla-camera-pw: pw_stream_connect failed: %d\n", ret);
		pw_stream_destroy(d.stream);
		pw_main_loop_destroy(d.loop);
		return 1;
	}

	fprintf(stderr, "np545xla-camera-pw: ready (idle 0 mW, waiting for PipeWire clients)\n");
	pw_main_loop_run(d.loop);

	update_timer(&d, false);
	stop_worker(&d);
	pw_stream_destroy(d.stream);
	pw_core_disconnect(d.core);
	pw_context_destroy(d.context);
	pw_main_loop_destroy(d.loop);
	pw_deinit();
	free(d.frame_buf);
	pthread_mutex_destroy(&d.frame_lock);
	return 0;
}
