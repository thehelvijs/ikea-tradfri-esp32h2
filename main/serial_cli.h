#pragma once

/* Line-based command interface on USB Serial/JTAG (/dev/ttyACM0).
 * Every response is a single line starting with "OK", "ERR", "DEV" or "EVT". */
void serial_cli_init(void);

/* Thread-safe: prints one complete line (newline appended). Never blocks long if no host reads. */
void cli_printf(const char* fmt, ...) __attribute__((format(printf, 1, 2)));
