#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

/* NIAWELL V41 native TX engine.
 * Raspberry Pi 3A+/Zero2W BCM GPIO through /dev/gpiomem.
 * Physical Pin13 = BCM GPIO27 = software-UART TX.
 * Timing-critical bit generation is done in native C, not Python.
 */

#define DEFAULT_GPIO 27
#define DEFAULT_BAUD 9600
#define GPFSEL0 0x00
#define GPSET0  0x1C
#define GPCLR0  0x28
#define GPLEV0  0x34

static volatile uint32_t *gpio_regs = NULL;
static int gpio_fd = -1;

static inline uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC_RAW, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static inline void spin_until(uint64_t target) {
    while (mono_ns() < target) {
#if defined(__aarch64__) || defined(__arm__)
        __asm__ __volatile__("yield" ::: "memory");
#elif defined(__x86_64__) || defined(__i386__)
        __asm__ __volatile__("pause" ::: "memory");
#endif
    }
}

static int gpio_open_map(void) {
    const char *paths[] = {"/dev/gpiomem", "/dev/gpiomem0", NULL};
    for (int i = 0; paths[i]; ++i) {
        gpio_fd = open(paths[i], O_RDWR | O_SYNC | O_CLOEXEC);
        if (gpio_fd >= 0) break;
    }
    if (gpio_fd < 0) return -1;
    void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, gpio_fd, 0);
    if (p == MAP_FAILED) {
        close(gpio_fd); gpio_fd = -1; return -1;
    }
    gpio_regs = (volatile uint32_t *)p;
    return 0;
}

static void gpio_close_map(void) {
    if (gpio_regs) { munmap((void *)gpio_regs, 4096); gpio_regs = NULL; }
    if (gpio_fd >= 0) { close(gpio_fd); gpio_fd = -1; }
}

static inline void gpio_mode_output(unsigned gpio) {
    unsigned reg = gpio / 10;
    unsigned shift = (gpio % 10) * 3;
    uint32_t v = gpio_regs[reg];
    v &= ~(7u << shift);
    v |=  (1u << shift);
    gpio_regs[reg] = v;
    __sync_synchronize();
}

static inline void gpio_mode_input(unsigned gpio) {
    unsigned reg = gpio / 10;
    unsigned shift = (gpio % 10) * 3;
    uint32_t v = gpio_regs[reg];
    v &= ~(7u << shift);
    gpio_regs[reg] = v;
    __sync_synchronize();
}

static inline void gpio_write(unsigned gpio, int level) {
    if (level) gpio_regs[GPSET0/4] = (1u << gpio);
    else       gpio_regs[GPCLR0/4] = (1u << gpio);
    __sync_synchronize();
}

static int hex_nibble(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return 10 + c - 'a';
    if (c >= 'A' && c <= 'F') return 10 + c - 'A';
    return -1;
}

static uint8_t *parse_hex(const char *s, size_t *out_len) {
    size_t n = strlen(s);
    if ((n & 1u) != 0) return NULL;
    size_t bytes = n / 2;
    uint8_t *buf = calloc(bytes ? bytes : 1, 1);
    if (!buf) return NULL;
    for (size_t i = 0; i < bytes; ++i) {
        int a = hex_nibble(s[i*2]), b = hex_nibble(s[i*2+1]);
        if (a < 0 || b < 0) { free(buf); return NULL; }
        buf[i] = (uint8_t)((a << 4) | b);
    }
    *out_len = bytes;
    return buf;
}

static void best_effort_realtime(void) {
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(0, &set);
    (void)sched_setaffinity(0, sizeof(set), &set);
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = 60;
    (void)sched_setscheduler(0, SCHED_FIFO, &sp);
    (void)mlockall(MCL_CURRENT | MCL_FUTURE);
}

static int tx_bytes(unsigned gpio, unsigned baud, const uint8_t *data, size_t len, unsigned lead_us) {
    if (!baud || baud > 115200) return 2;
    const uint64_t bit_ns = (1000000000ULL + baud/2) / baud;
    gpio_mode_output(gpio);
    gpio_write(gpio, 1);
    if (lead_us) usleep(lead_us);

    best_effort_realtime();
    uint64_t t = mono_ns() + bit_ns * 2;
    for (size_t i = 0; i < len; ++i) {
        const uint8_t ch = data[i];
        spin_until(t); gpio_write(gpio, 0); t += bit_ns; /* start */
        for (unsigned b = 0; b < 8; ++b) {
            spin_until(t); gpio_write(gpio, (ch >> b) & 1u); t += bit_ns;
        }
        spin_until(t); gpio_write(gpio, 1); t += bit_ns; /* stop */
    }
    spin_until(t);
    gpio_write(gpio, 1);
    return 0;
}

int main(int argc, char **argv) {
    unsigned gpio = DEFAULT_GPIO, baud = DEFAULT_BAUD, lead_us = 6000;
    const char *hex = NULL;
    for (int i = 1; i < argc; ++i) {
        if (!strcmp(argv[i], "--gpio") && i+1 < argc) gpio = (unsigned)strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--baud") && i+1 < argc) baud = (unsigned)strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--lead-us") && i+1 < argc) lead_us = (unsigned)strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--hex") && i+1 < argc) hex = argv[++i];
        else if (!strcmp(argv[i], "--selftest")) {
            printf("NIAWELL_NATIVE_TX_V41 gpio=%u baud=%u\n", gpio, baud);
            return 0;
        } else {
            fprintf(stderr, "usage: %s [--gpio N] [--baud N] [--lead-us N] --hex HEX\n", argv[0]);
            return 64;
        }
    }
    if (!hex) { fprintf(stderr, "missing --hex\n"); return 64; }
    size_t len = 0;
    uint8_t *data = parse_hex(hex, &len);
    if (!data) { fprintf(stderr, "invalid hex\n"); return 65; }
    if (gpio > 31) { free(data); fprintf(stderr, "GPIO out of range\n"); return 66; }
    if (gpio_open_map() != 0) { free(data); perror("gpiomem"); return 67; }
    int rc = tx_bytes(gpio, baud, data, len, lead_us);
    gpio_write(gpio, 1);
    gpio_mode_input(gpio);
    gpio_close_map();
    free(data);
    return rc;
}
