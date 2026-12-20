/*
 * soapy_iq_stream - stream raw I/Q from any SoapySDR device and retune it
 * while it runs.
 *
 * rx_sdr can only be given a frequency when it starts, so every retune of
 * the waterfall meant closing the receiver and opening it again. That takes
 * a second or more, and on receivers that go through a vendor service
 * (SDRplay) the reopen often fails because the device is still being
 * released. This tool keeps the device open and takes commands on stdin:
 *
 *     F <hz>      tune to a new centre frequency
 *     G <gain>    set gain: a number, or name=value[,name=value...]
 *     Q           stop
 *
 * Output is interleaved I/Q on stdout: unsigned 8-bit by default, the same as
 * "rx_sdr -F CU8", or signed 16-bit with -b 16.
 *
 * Build: cc -O2 -o soapy_iq_stream soapy_iq_stream.c -lSoapySDR
 */
#include <SoapySDR/Device.h>
#include <SoapySDR/Formats.h>
#include <SoapySDR/Version.h>

#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t stop_requested = 0;

static void on_signal(int signum)
{
    (void)signum;
    stop_requested = 1;
}

static double now_seconds(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static void usage(const char *prog)
{
    fprintf(stderr,
            "Usage: %s -d <soapy device args> -f <hz> -s <sample rate> [-g <gain>] [-c <channel>] [-b 8|16] [-T]\n"
            "  -g  a number (overall gain) or name=value[,name=value...]; omit for automatic gain\n"
            "  -T  enable the bias tee, where the driver has one\n"
            "Commands on stdin: 'F <hz>' retune, 'G <gain>' set gain, 'Q' quit.\n"
            "  -b  bits per sample on stdout: 8 (unsigned, the default) or 16 (signed)\n"
            "Writes interleaved I/Q to stdout.\n",
            prog);
}

/* What the receiver ended up with, so that the log shows it. */
static void report_gain(SoapySDRDevice *dev, size_t channel)
{
    char line[512];
    int used = snprintf(line, sizeof(line), "gain: %s, overall %.1f dB",
                        SoapySDRDevice_getGainMode(dev, SOAPY_SDR_RX, channel) ? "automatic" : "manual",
                        SoapySDRDevice_getGain(dev, SOAPY_SDR_RX, channel));
    size_t count = 0;
    char **names = SoapySDRDevice_listGains(dev, SOAPY_SDR_RX, channel, &count);
    for (size_t i = 0; i < count && used > 0 && (size_t)used < sizeof(line); i++) {
        used += snprintf(line + used, sizeof(line) - (size_t)used, ", %s=%.0f", names[i],
                         SoapySDRDevice_getGainElement(dev, SOAPY_SDR_RX, channel, names[i]));
    }
    SoapySDRStrings_clear(&names, count);
    fprintf(stderr, "%s\n", line);
}

/* Nothing: automatic gain. A number: the overall gain. name=value pairs set
 * individual stages, and AGC=1 among them keeps automatic gain on for the
 * stages it controls (an SDRplay sets its IF gain itself and is told only
 * the RF stage). */
static void apply_gain(SoapySDRDevice *dev, size_t channel, const char *spec)
{
    if (spec == NULL || *spec == '\0' || strcmp(spec, "auto") == 0) {
        SoapySDRDevice_setGainMode(dev, SOAPY_SDR_RX, channel, true);
        report_gain(dev, channel);
        return;
    }
    if (strchr(spec, '=') == NULL) {
        SoapySDRDevice_setGainMode(dev, SOAPY_SDR_RX, channel, false);
        if (SoapySDRDevice_setGain(dev, SOAPY_SDR_RX, channel, atof(spec)) != 0)
            fprintf(stderr, "setGain failed: %s\n", SoapySDRDevice_lastError());
        report_gain(dev, channel);
        return;
    }
    SoapySDRKwargs stages = SoapySDRKwargs_fromString(spec);
    bool automatic = false;
    for (size_t i = 0; i < stages.size; i++) {
        if (strcmp(stages.keys[i], "AGC") == 0) automatic = atoi(stages.vals[i]) != 0;
    }
    SoapySDRDevice_setGainMode(dev, SOAPY_SDR_RX, channel, automatic);
    for (size_t i = 0; i < stages.size; i++) {
        if (strcmp(stages.keys[i], "AGC") == 0) continue;
        if (SoapySDRDevice_setGainElement(dev, SOAPY_SDR_RX, channel, stages.keys[i], atof(stages.vals[i])) != 0)
            fprintf(stderr, "setGainElement %s failed: %s\n", stages.keys[i], SoapySDRDevice_lastError());
    }
    SoapySDRKwargs_clear(&stages);
    report_gain(dev, channel);
}

static void handle_command(SoapySDRDevice *dev, size_t channel, char *line)
{
    while (*line == ' ' || *line == '\t') line++;
    char cmd = *line;
    char *arg = line + 1;
    while (*arg == ' ' || *arg == '\t') arg++;

    if (cmd == 'F' || cmd == 'f') {
        double hz = atof(arg);
        if (hz <= 0) {
            fprintf(stderr, "ignoring retune to '%s'\n", arg);
        } else if (SoapySDRDevice_setFrequency(dev, SOAPY_SDR_RX, channel, hz, NULL) != 0) {
            fprintf(stderr, "retune to %.0f Hz failed: %s\n", hz, SoapySDRDevice_lastError());
        } else {
            fprintf(stderr, "retuned to %.0f Hz\n", hz);
        }
    } else if (cmd == 'G' || cmd == 'g') {
        apply_gain(dev, channel, arg);
    } else if (cmd == 'Q' || cmd == 'q') {
        stop_requested = 1;
    }
}

/* Reads whatever is waiting on stdin without blocking. Returns 0 at EOF. */
static int poll_commands(SoapySDRDevice *dev, size_t channel)
{
    static char pending[256];
    static size_t used = 0;
    char chunk[128];

    for (;;) {
        ssize_t got = read(STDIN_FILENO, chunk, sizeof(chunk));
        if (got == 0) return 0;
        if (got < 0) return (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) ? 1 : 0;
        for (ssize_t i = 0; i < got; i++) {
            char c = chunk[i];
            if (c == '\n' || c == '\r') {
                pending[used] = '\0';
                if (used > 0) handle_command(dev, channel, pending);
                used = 0;
            } else if (used < sizeof(pending) - 1) {
                pending[used++] = c;
            }
        }
    }
}

static int write_all(const uint8_t *data, size_t len)
{
    while (len > 0) {
        ssize_t put = write(STDOUT_FILENO, data, len);
        if (put < 0) {
            if (errno == EINTR) {
                if (stop_requested) return -1;
                continue;
            }
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                /* The reader gave us a non-blocking pipe: wait until it has room. */
                struct pollfd room = {STDOUT_FILENO, POLLOUT, 0};
                poll(&room, 1, 200);
                if (stop_requested) return -1;
                continue;
            }
            return -1;
        }
        data += put;
        len -= (size_t)put;
    }
    return 0;
}

int main(int argc, char **argv)
{
    const char *device_args = "";
    const char *gain = NULL;
    double frequency = 0, sample_rate = 0;
    size_t channel = 0;
    int bias_tee = 0;
    int sample_bits = 8;
    int opt;

    while ((opt = getopt(argc, argv, "d:f:s:g:c:b:Th")) != -1) {
        switch (opt) {
        case 'd': device_args = optarg; break;
        case 'f': frequency = atof(optarg); break;
        case 's': sample_rate = atof(optarg); break;
        case 'g': gain = optarg; break;
        case 'c': channel = (size_t)atoi(optarg); break;
        case 'b': sample_bits = atoi(optarg) == 16 ? 16 : 8; break;
        case 'T': bias_tee = 1; break;
        case 'h': usage(argv[0]); return 0;
        default: usage(argv[0]); return 2;
        }
    }
    if (frequency <= 0 || sample_rate <= 0) {
        usage(argv[0]);
        return 2;
    }

    /* No SA_RESTART: a write blocked on a full pipe must notice the signal. */
    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = on_signal;
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    signal(SIGPIPE, SIG_IGN);

    SoapySDRDevice *dev = SoapySDRDevice_makeStrArgs(device_args);
    if (dev == NULL) {
        fprintf(stderr, "SoapySDRDevice_make failed: %s\n", SoapySDRDevice_lastError());
        fprintf(stderr, "Failed to open sdr device matching '%s'.\n", device_args);
        return 1;
    }

    int rc = 1;
    SoapySDRStream *stream = NULL;
    float *samples = NULL;
    uint8_t *bytes = NULL;

    if (SoapySDRDevice_setSampleRate(dev, SOAPY_SDR_RX, channel, sample_rate) != 0) {
        fprintf(stderr, "setSampleRate failed: %s\n", SoapySDRDevice_lastError());
        goto done;
    }
    if (SoapySDRDevice_setFrequency(dev, SOAPY_SDR_RX, channel, frequency, NULL) != 0) {
        fprintf(stderr, "setFrequency failed: %s\n", SoapySDRDevice_lastError());
        goto done;
    }
    fprintf(stderr, "device open, tuned to %.0f Hz\n", frequency);
    apply_gain(dev, channel, gain);
    if (bias_tee) {
        /* Drivers name this setting differently; one that lacks it ignores the write. */
        SoapySDRDevice_writeSetting(dev, "biastee", "true");
        SoapySDRDevice_writeSetting(dev, "biasT_ctrl", "true");
    }

#if SOAPY_SDR_API_VERSION >= 0x00080000
    stream = SoapySDRDevice_setupStream(dev, SOAPY_SDR_RX, SOAPY_SDR_CF32, &channel, 1, NULL);
    if (stream == NULL) {
#else
    if (SoapySDRDevice_setupStream(dev, &stream, SOAPY_SDR_RX, SOAPY_SDR_CF32, &channel, 1, NULL) != 0) {
        stream = NULL;
#endif
        fprintf(stderr, "setupStream failed: %s\n", SoapySDRDevice_lastError());
        goto done;
    }

    size_t block = SoapySDRDevice_getStreamMTU(dev, stream);
    if (block < 1024) block = 1024;
    if (block > 65536) block = 65536;
    samples = malloc(block * 2 * sizeof(float));
    bytes = malloc(block * 2 * (size_t)(sample_bits / 8));
    if (samples == NULL || bytes == NULL) {
        fprintf(stderr, "out of memory\n");
        goto done;
    }

    if (SoapySDRDevice_activateStream(dev, stream, 0, 0, 0) != 0) {
        fprintf(stderr, "activateStream failed: %s\n", SoapySDRDevice_lastError());
        goto done;
    }

    int stdin_open = 1;
    int flags = fcntl(STDIN_FILENO, F_GETFL, 0);
    if (flags == -1 || fcntl(STDIN_FILENO, F_SETFL, flags | O_NONBLOCK) == -1) stdin_open = 0;

#ifdef __linux__
#ifndef F_SETPIPE_SZ
#define F_SETPIPE_SZ 1031
#endif
    /* A pipe holds 64 kB by default: 16 ms of samples at 2 MS/s. A reader that
     * pauses longer than that stalls us, the driver's own buffer overflows and
     * it throws away everything it holds. Ask for room for a second or so. */
    {
        static const int sizes[] = {8 << 20, 4 << 20, 1 << 20};
        for (size_t i = 0; i < sizeof(sizes) / sizeof(sizes[0]); i++) {
            int got_size = fcntl(STDOUT_FILENO, F_SETPIPE_SZ, sizes[i]);
            if (got_size > 0) {
                fprintf(stderr, "output buffer: %d bytes\n", got_size);
                break;
            }
        }
    }
#endif
    fprintf(stderr, "streaming %.0f Hz at %.0f samples/s\n", frequency, sample_rate);
    rc = 0;
    double last_data = now_seconds();
    int read_errors = 0;
    /* A line every five seconds while anything is off, so that a stalled
     * stream can be told from a slow reader in the log. */
    double last_report = now_seconds();
    unsigned long long written = 0, written_at_report = 0;
    unsigned long overflows = 0, timeouts = 0, overflows_at_report = 0;

    while (!stop_requested) {
        if (stdin_open) stdin_open = poll_commands(dev, channel);
        if (stop_requested) break;

        double now = now_seconds();
        if (now - last_report >= 5.0) {
            if (written == written_at_report || overflows != overflows_at_report) {
                fprintf(stderr, "status: %llu bytes in the last %.0f s, %lu overflows and %lu timeouts in all\n",
                        written - written_at_report, now - last_report, overflows, timeouts);
            }
            last_report = now;
            written_at_report = written;
            overflows_at_report = overflows;
        }

        void *buffers[] = {samples};
        int stream_flags = 0;
        long long time_ns = 0;
        int got = SoapySDRDevice_readStream(dev, stream, buffers, block, &stream_flags, &time_ns, 100000);
        if (got == SOAPY_SDR_TIMEOUT) {
            timeouts++;
            /* Ten seconds without a sample: the device has gone away. Measured
             * on the clock, not by counting reads: while it starts or retunes,
             * the SDRplay driver reports a timeout at once instead of waiting. */
            if (now_seconds() - last_data > 10.0) {
                fprintf(stderr, "no samples from the device, giving up\n");
                rc = 1;
                break;
            }
            usleep(2000);
            continue;
        }
        if (got == SOAPY_SDR_OVERFLOW) {
            overflows++;
            continue;
        }
        if (got < 0) {
            /* Drivers report passing trouble (a restart after a retune, a
             * dropped buffer) as an error; only a run of them is fatal. */
            if (read_errors++ == 0) fprintf(stderr, "readStream: %s\n", SoapySDR_errToStr(got));
            if (read_errors > 200) {
                fprintf(stderr, "readStream keeps failing (%s), giving up\n", SoapySDR_errToStr(got));
                rc = 1;
                break;
            }
            usleep(10000);
            continue;
        }
        if (got == 0) continue;
        last_data = now_seconds();
        read_errors = 0;

        size_t count = (size_t)got * 2;
        if (sample_bits == 16) {
            /* Signed 16-bit, native byte order. Eight bits leave a receiver
             * whose automatic gain sits well below full scale (an SDRplay
             * aims 30 dB down) with only three or four bits of signal. */
            int16_t *words = (int16_t *)bytes;
            for (size_t i = 0; i < count; i++) {
                float scaled = samples[i] * 32767.0f;
                words[i] = scaled <= -32768.0f ? -32768 : (scaled >= 32767.0f ? 32767 : (int16_t)scaled);
            }
            count *= 2;
        } else {
            for (size_t i = 0; i < count; i++) {
                float scaled = samples[i] * 127.5f + 127.5f;
                bytes[i] = scaled <= 0.0f ? 0 : (scaled >= 255.0f ? 255 : (uint8_t)scaled);
            }
        }
        written += count;
        if (write_all(bytes, count) != 0) {
            /* The reader went away, or we were told to stop. */
            if (!stop_requested) fprintf(stderr, "stopping: cannot write samples: %s\n", strerror(errno));
            break;
        }
    }
    if (stop_requested) fprintf(stderr, "stopping: asked to stop\n");

    SoapySDRDevice_deactivateStream(dev, stream, 0, 0);

done:
    if (stream != NULL) SoapySDRDevice_closeStream(dev, stream);
    free(samples);
    free(bytes);
    SoapySDRDevice_unmake(dev);
    return rc;
}
