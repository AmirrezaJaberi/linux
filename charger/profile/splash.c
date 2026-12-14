#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <ctype.h>
#include <fcntl.h>
#include <linux/fb.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;
static void stop(int unused) { (void)unused; stopping = 1; }
static double now(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t)) return 0;
    return (double)t.tv_sec + (double)t.tv_nsec / 1000000000.0;
}
static int token(FILE *f, char *out, size_t capacity) {
    int c;
    do {
        c = fgetc(f);
        if (c == '#') { while ((c = fgetc(f)) != EOF && c != '\n') {} }
    } while (c != EOF && isspace((unsigned char)c));
    size_t n = 0;
    while (c != EOF && !isspace((unsigned char)c)) {
        if (n + 1 >= capacity) return -1;
        out[n++] = (char)c;
        c = fgetc(f);
    }
    if (c == '\r') { int next = fgetc(f); if (next != '\n' && next != EOF) ungetc(next, f); }
    out[n] = 0;
    return n ? 0 : -1;
}
static unsigned char *load(const char *path, unsigned *w, unsigned *h) {
    char magic[16], sw[16], sh[16], max[16];
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    if (token(f, magic, sizeof magic) || strcmp(magic, "P6") ||
        token(f, sw, sizeof sw) || token(f, sh, sizeof sh) ||
        token(f, max, sizeof max) || strcmp(max, "255") ||
        sscanf(sw, "%u", w) != 1 || sscanf(sh, "%u", h) != 1 ||
        !*w || !*h || *w > 4096 || *h > 4096) {
        fclose(f); errno = EINVAL; return NULL;
    }
    size_t size = (size_t)*w * *h * 3;
    unsigned char *rgb = malloc(size);
    if (!rgb || fread(rgb, 1, size, f) != size) {
        free(rgb); fclose(f); errno = EINVAL; return NULL;
    }
    fclose(f); return rgb;
}
static uint32_t channel(unsigned value, struct fb_bitfield field) {
    if (!field.length) return 0;
    uint64_t max = (UINT64_C(1) << field.length) - 1;
    return (uint32_t)(((value * max + 127) / 255) << field.offset);
}
static int paint(const unsigned char *rgb, unsigned width, unsigned height) {
    struct fb_fix_screeninfo fixed;
    struct fb_var_screeninfo var;
    int fd = open("/dev/fb0", O_RDWR | O_CLOEXEC);
    if (fd < 0) return -1;
    if (ioctl(fd, FBIOGET_FSCREENINFO, &fixed) || ioctl(fd, FBIOGET_VSCREENINFO, &var)) {
        close(fd); return -1;
    }
    unsigned bytes = var.bits_per_pixel / 8;
    if (fixed.type != FB_TYPE_PACKED_PIXELS || fixed.visual != FB_VISUAL_TRUECOLOR ||
        (bytes != 2 && bytes != 3 && bytes != 4) || var.bits_per_pixel % 8 ||
        width != var.xres || height != var.yres || !fixed.smem_len ||
        var.red.length > 16 || var.green.length > 16 || var.blue.length > 16 || var.transp.length > 16 ||
        var.red.offset + var.red.length > var.bits_per_pixel ||
        var.green.offset + var.green.length > var.bits_per_pixel ||
        var.blue.offset + var.blue.length > var.bits_per_pixel ||
        var.transp.offset + var.transp.length > var.bits_per_pixel ||
        (uint64_t)(var.xoffset + (uint64_t)width) * bytes > fixed.line_length ||
        (uint64_t)(var.yoffset + (uint64_t)height - 1) * fixed.line_length +
        (uint64_t)(var.xoffset + (uint64_t)width) * bytes > fixed.smem_len) {
        close(fd); errno = ENOTSUP; return -1;
    }
    unsigned char *map = mmap(NULL, fixed.smem_len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (map == MAP_FAILED) { close(fd); return -1; }
    for (unsigned y = 0; y < height; ++y) {
        unsigned char *row = map + (size_t)(y + var.yoffset) * fixed.line_length + (size_t)var.xoffset * bytes;
        for (unsigned x = 0; x < width; ++x) {
            const unsigned char *pixel = rgb + ((size_t)y * width + x) * 3;
            uint32_t packed = channel(pixel[0], var.red) | channel(pixel[1], var.green) |
                              channel(pixel[2], var.blue) | channel(255, var.transp);
            for (unsigned b = 0; b < bytes; ++b) row[(size_t)x * bytes + b] = (unsigned char)(packed >> (b * 8));
        }
    }
    __sync_synchronize();
    munmap(map, fixed.smem_len); close(fd); return 0;
}
static void framebuffer_name(char *name, size_t capacity) {
    FILE *f = fopen("/sys/class/graphics/fb0/name", "r");
    name[0] = 0;
    if (f) { if (!fgets(name, (int)capacity, f)) name[0] = 0; fclose(f); }
}
int main(int argc, char **argv) {
    int check = argc == 3 && !strcmp(argv[1], "--check");
    if (argc != 2 && !check) { fprintf(stderr, "Usage: %s [--check] image.ppm\n", argv[0]); return 2; }
    unsigned width, height;
    unsigned char *rgb = load(argv[check ? 2 : 1], &width, &height);
    if (!rgb) { perror("load splash"); return 1; }
    if (check) { printf("VALID_SPLASH %ux%u RGB24\n", width, height); free(rgb); return 0; }
    signal(SIGTERM, stop); signal(SIGINT, stop);
    int painted = 0;
    double started = now();
    char previous[128] = "", current[128];
    while (!stopping && access("/run/charger-fastboot/ready", F_OK) && access("/tmp/niawell-ui-ready", F_OK)) {
        framebuffer_name(current, sizeof current);
        if ((!painted || strcmp(previous, current)) && !paint(rgb, width, height)) {
            double timestamp = now();
            printf("SPLASH_FRAMEBUFFER_WRITTEN %.6f seconds since kernel start\n", timestamp); fflush(stdout);
            if (!painted) {
                FILE *f = fopen("/run/charger-fastboot/splash-first.monotonic", "w");
                if (f) { fprintf(f, "%.6f\n", timestamp); fclose(f); }
            }
            painted = 1;
            snprintf(previous, sizeof previous, "%s", current);
        }
        if (!painted && now() - started > 30) { fprintf(stderr, "No matching writable framebuffer in 30 seconds\n"); free(rgb); return 1; }
        struct timespec pause = { .tv_sec = 0, .tv_nsec = 50000000 };
        nanosleep(&pause, NULL);
    }
    free(rgb); return 0;
}
