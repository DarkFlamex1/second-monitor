// Lets the compositor draw into buffers on an NVIDIA card, and turns those into
// HEVC video there, so that the picture never passes through normal memory.
// video.py uses this through ctypes, always from the same thread: moving an
// OpenGL context to another one takes 40 ms. ../build-video compiles it.
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl3.h>
#include <GLES2/gl2ext.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <gbm.h>
#include <libavcodec/avcodec.h>
#include <libavutil/hwcontext.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

// The few parts of CUDA that are needed; its header is not usually installed
typedef struct {
    size_t x, y;
    int kind;  // 2 is memory on the card, 3 an array
    const void *host;
    uint64_t dev;
    void *array;
    size_t pitch;
} Side;
typedef struct { Side src, dst; size_t w, h; } Copy2D;  // CUDA_MEMCPY2D
typedef struct { void *ctx, *stream, *internal; } CudaDevice;  // AVCUDADeviceContext
static struct {
    int (*push)(void *), (*pop)(void **);
    int (*add)(void **, unsigned, unsigned, unsigned), (*drop)(void *);
    int (*map)(unsigned, void **, void *), (*unmap)(unsigned, void **, void *);
    int (*array)(void **, void *, unsigned, unsigned);
    int (*copy)(const Copy2D *);
} cu;

#define BUFFERS 8
#define PLANES 3
typedef struct {
    int fd, w, h, count, shared[PLANES];
    uint32_t format;
    struct gbm_device *gbm;
    struct gbm_bo *bo[BUFFERS];
    EGLImage image[BUFFERS];
    GLuint from[BUFFERS], plane[PLANES], fbo, prog;
    EGLDisplay dpy;
    EGLContext ctx;
    void *cuda, *res[PLANES];
    AVBufferRef *dev, *pool;
    AVCodecContext *enc;
    AVPacket *pkt;
    int64_t pts;
} Video;

static char problem[300];
const char *video_problem(void) { return problem; }

static int fail(const char *form, ...) {
    va_list a;
    va_start(a, form);
    vsnprintf(problem, sizeof problem, form, a);
    va_end(a);
    return -1;
}

static double ms(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e3 + t.tv_nsec / 1e6;
}

static int load_cuda(void) {
    void *l = dlopen("libcuda.so.1", RTLD_NOW);
    if (!l) return fail("NVIDIA's CUDA library is missing");
    cu.push = dlsym(l, "cuCtxPushCurrent_v2");
    cu.pop = dlsym(l, "cuCtxPopCurrent_v2");
    cu.add = dlsym(l, "cuGraphicsGLRegisterImage");
    cu.drop = dlsym(l, "cuGraphicsUnregisterResource");
    cu.map = dlsym(l, "cuGraphicsMapResources");
    cu.unmap = dlsym(l, "cuGraphicsUnmapResources");
    cu.array = dlsym(l, "cuGraphicsSubResourceGetMappedArray");
    cu.copy = dlsym(l, "cuMemcpy2D_v2");
    if (!cu.push || !cu.pop || !cu.add || !cu.drop || !cu.map || !cu.unmap || !cu.array || !cu.copy)
        return fail("NVIDIA's CUDA library is too old");
    return 0;
}

static void attach(GLuint prog, GLenum kind, const char *text) {
    GLuint s = glCreateShader(kind);
    glShaderSource(s, 1, &text, 0);
    glCompileShader(s);
    glAttachShader(prog, s);
    glDeleteShader(s);
}

static int open_gl(Video *v, const char *node) {
    v->fd = open(node, O_RDWR | O_CLOEXEC);
    if (v->fd < 0 || !(v->gbm = gbm_create_device(v->fd))) return fail("cannot open %s", node);
    v->dpy = eglGetPlatformDisplay(EGL_PLATFORM_GBM_KHR, v->gbm, 0);
    if (!eglInitialize(v->dpy, 0, 0)) { v->dpy = 0; return fail("no OpenGL on %s", node); }
    eglBindAPI(EGL_OPENGL_ES_API);
    EGLint want[] = {EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE};
    v->ctx = eglCreateContext(v->dpy, EGL_NO_CONFIG_KHR, 0, want);
    if (!v->ctx || !eglMakeCurrent(v->dpy, 0, 0, v->ctx)) return fail("no OpenGL context (%x)", eglGetError());
    // One picture for each of Y, U and V: BT.709, 16 to 235 and 240
    glGenTextures(PLANES, v->plane);
    glGenFramebuffers(1, &v->fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, v->fbo);
    GLenum all[PLANES];
    for (int i = 0; i < PLANES; i++) {
        glBindTexture(GL_TEXTURE_2D, v->plane[i]);
        glTexStorage2D(GL_TEXTURE_2D, 1, GL_R8, v->w, v->h);
        all[i] = GL_COLOR_ATTACHMENT0 + i;
        glFramebufferTexture2D(GL_FRAMEBUFFER, all[i], GL_TEXTURE_2D, v->plane[i], 0);
    }
    glDrawBuffers(PLANES, all);
    if (glCheckFramebufferStatus(GL_FRAMEBUFFER) != GL_FRAMEBUFFER_COMPLETE) return fail("cannot draw colours");
    v->prog = glCreateProgram();
    attach(v->prog, GL_VERTEX_SHADER,
        "#version 300 es\n"
        "void main(){vec2 p=vec2(gl_VertexID&1,gl_VertexID>>1)*4.-1.;gl_Position=vec4(p,0,1);}");
    attach(v->prog, GL_FRAGMENT_SHADER,
        "#version 300 es\n"
        "precision highp float;uniform sampler2D t;"
        "layout(location=0) out float y;layout(location=1) out float u;layout(location=2) out float v;"
        "void main(){vec3 c=texelFetch(t,ivec2(gl_FragCoord.xy),0).rgb;"
        "float l=dot(c,vec3(.2126,.7152,.0722));"
        "y=(16.+219.*l)/255.;u=(128.+224.*(c.b-l)/1.8556)/255.;v=(128.+224.*(c.r-l)/1.5748)/255.;}");
    glLinkProgram(v->prog);
    GLint ok;
    glGetProgramiv(v->prog, GL_LINK_STATUS, &ok);
    if (!ok) return fail("the shader does not work here");
    glUseProgram(v->prog);
    glViewport(0, 0, v->w, v->h);
    return 0;
}

static int open_encoder(Video *v, const char *qp) {
    if (av_hwdevice_ctx_create(&v->dev, AV_HWDEVICE_TYPE_CUDA, 0, 0, 0) < 0) return fail("CUDA does not start");
    v->cuda = ((CudaDevice *)((AVHWDeviceContext *)v->dev->data)->hwctx)->ctx;
    int e = 0;
    cu.push(v->cuda);
    for (int i = 0; i < PLANES && !e; i++)
        if (!(e = cu.add(&v->res[i], v->plane[i], GL_TEXTURE_2D, 1))) v->shared[i] = 1;
    cu.pop(0);
    if (e) return fail("CUDA cannot read from OpenGL (%d)", e);
    v->pool = av_hwframe_ctx_alloc(v->dev);
    AVHWFramesContext *p = (void *)v->pool->data;
    p->format = AV_PIX_FMT_CUDA;
    p->sw_format = AV_PIX_FMT_YUV444P;
    p->width = v->w;
    p->height = v->h;
    const AVCodec *codec = avcodec_find_encoder_by_name("hevc_nvenc");
    if (!codec) return fail("ffmpeg has no hevc_nvenc");
    if (av_hwframe_ctx_init(v->pool) < 0) return fail("no memory on the card");
    AVCodecContext *x = v->enc = avcodec_alloc_context3(codec);
    x->width = v->w;
    x->height = v->h;
    x->time_base = (AVRational){1, 60};
    x->framerate = (AVRational){60, 1};
    x->gop_size = -1;  // whole pictures only when asked for
    x->max_b_frames = 0;
    x->pix_fmt = AV_PIX_FMT_CUDA;
    x->hw_frames_ctx = av_buffer_ref(v->pool);
    x->colorspace = AVCOL_SPC_BT709;
    x->color_primaries = AVCOL_PRI_BT709;
    x->color_trc = AVCOL_TRC_IEC61966_2_1;
    x->color_range = AVCOL_RANGE_MPEG;
    AVDictionary *o = 0;
    const char *set[][2] = {{"preset", "p1"}, {"tune", "ull"}, {"profile", "rext"}, {"rc", "constqp"}, {"qp", qp},
                            {"delay", "0"}, {"zerolatency", "1"}, {"forced-idr", "1"}};
    for (size_t i = 0; i < sizeof set / sizeof *set; i++) av_dict_set(&o, set[i][0], set[i][1], 0);
    e = avcodec_open2(x, codec, &o);
    av_dict_free(&o);
    if (e < 0) return fail("the encoder does not start: %s", av_err2str(e));
    v->pkt = av_packet_alloc();
    return 0;
}

void video_close(Video *v) {
    av_packet_free(&v->pkt);
    avcodec_free_context(&v->enc);
    if (v->cuda) {
        cu.push(v->cuda);
        for (int i = 0; i < PLANES; i++) if (v->shared[i]) cu.drop(v->res[i]);
        cu.pop(0);
    }
    av_buffer_unref(&v->pool);
    av_buffer_unref(&v->dev);
    for (int i = 0; i < v->count; i++) {
        if (v->image[i]) eglDestroyImage(v->dpy, v->image[i]);
        gbm_bo_destroy(v->bo[i]);
    }
    if (v->dpy) {  // which also frees everything OpenGL made
        eglMakeCurrent(v->dpy, 0, 0, 0);
        if (v->ctx) eglDestroyContext(v->dpy, v->ctx);
        eglTerminate(v->dpy);
    }
    if (v->gbm) gbm_device_destroy(v->gbm);
    if (v->fd >= 0) close(v->fd);
    free(v);
}

// NULL when it does not work here; video_problem() then says why
Video *video_open(const char *node, int w, int h, uint32_t format, const char *qp) {
    av_log_set_level(AV_LOG_ERROR);
    Video *v = calloc(1, sizeof *v);
    v->fd = -1;
    v->w = w;
    v->h = h;
    v->format = format;
    if (load_cuda() || open_gl(v, node) || open_encoder(v, qp)) {
        video_close(v);
        return 0;
    }
    return v;
}

// One more buffer for the compositor. Returns its file, or -1; its number is
// how many there were before.
int video_buffer(Video *v, uint32_t *stride, uint32_t *offset, uint64_t *mod) {
    if (v->count == BUFFERS) return fail("too many pictures in use");
    int i = v->count, m = 0, f = -1;
    EGLint n = 0;
    EGLuint64KHR mods[64], good[64];
    EGLBoolean only[64];
    PFNEGLQUERYDMABUFMODIFIERSEXTPROC query = (void *)eglGetProcAddress("eglQueryDmaBufModifiersEXT");
    PFNGLEGLIMAGETARGETTEXTURE2DOESPROC use = (void *)eglGetProcAddress("glEGLImageTargetTexture2DOES");
    if (!query || !use || !query(v->dpy, v->format, 64, mods, only, &n))
        return fail("the card cannot share pictures");
    for (int k = 0; k < n; k++) if (!only[k] && mods[k]) good[m++] = mods[k];
    v->bo[i] = gbm_bo_create_with_modifiers2(v->gbm, v->w, v->h, v->format, good, m, GBM_BO_USE_RENDERING);
    if (!v->bo[i]) { fail("no memory on the card"); goto end; }
    v->count++;
    *stride = gbm_bo_get_stride(v->bo[i]);
    *offset = gbm_bo_get_offset(v->bo[i], 0);
    *mod = gbm_bo_get_modifier(v->bo[i]);
    if (gbm_bo_get_plane_count(v->bo[i]) != 1 || (f = gbm_bo_get_fd(v->bo[i])) < 0) { fail("an unusual buffer"); goto end; }
    EGLAttrib a[] = {EGL_WIDTH, v->w, EGL_HEIGHT, v->h, EGL_LINUX_DRM_FOURCC_EXT, v->format,
        EGL_DMA_BUF_PLANE0_FD_EXT, f, EGL_DMA_BUF_PLANE0_OFFSET_EXT, *offset, EGL_DMA_BUF_PLANE0_PITCH_EXT, *stride,
        EGL_DMA_BUF_PLANE0_MODIFIER_LO_EXT, *mod & 0xffffffff, EGL_DMA_BUF_PLANE0_MODIFIER_HI_EXT, *mod >> 32, EGL_NONE};
    v->image[i] = eglCreateImage(v->dpy, EGL_NO_CONTEXT, EGL_LINUX_DMA_BUF_EXT, 0, a);
    if (!v->image[i]) { fail("cannot use the buffer (%x)", eglGetError()); close(f); f = -1; goto end; }
    glGenTextures(1, &v->from[i]);
    glBindTexture(GL_TEXTURE_2D, v->from[i]);
    use(GL_TEXTURE_2D, v->image[i]);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST);
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_NEAREST);
end:
    return f;
}

// Encode buffer i; with key as a whole picture. Returns the size or -1. took:
// ms for getting it to the encoder, and for encoding.
int video_encode(Video *v, int i, int key, const uint8_t **data, double *took) {
    double a = ms();
    glBindTexture(GL_TEXTURE_2D, v->from[i]);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    glFlush();
    AVFrame *f = av_frame_alloc();
    int e = av_hwframe_get_buffer(v->pool, f, 0);
    if (e >= 0) {
        cu.push(v->cuda);
        e = cu.map(PLANES, v->res, 0);
        if (!e) {
            for (int p = 0; p < PLANES && !e; p++) {
                void *array = 0;
                e = cu.array(&array, v->res[p], 0, 0);
                Copy2D c = {.src = {.kind = 3, .array = array},
                            .dst = {.kind = 2, .dev = (uint64_t)f->data[p], .pitch = f->linesize[p]}, .w = v->w, .h = v->h};
                if (!e) e = cu.copy(&c);
            }
            cu.unmap(PLANES, v->res, 0);
        }
        cu.pop(0);
        if (e) e = fail("the copy on the card failed (%d)", e);
    } else fail("no memory on the card");
    double b = ms();
    if (e >= 0) {
        f->pts = v->pts++;
        f->pict_type = key ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
        f->colorspace = AVCOL_SPC_BT709;
        f->color_range = AVCOL_RANGE_MPEG;
        av_packet_unref(v->pkt);
        e = avcodec_send_frame(v->enc, f);
        if (e >= 0) e = avcodec_receive_packet(v->enc, v->pkt);
        if (e < 0) fail("encoding failed: %s", av_err2str(e));
    }
    av_frame_free(&f);
    if (e < 0) return -1;
    took[0] = b - a;
    took[1] = ms() - b;
    *data = v->pkt->data;
    return v->pkt->size;
}
