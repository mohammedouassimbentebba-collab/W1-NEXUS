/**
 * W1™ NEXUS — Native C Aerospace Sandbox Core (w1_sandbox.c)
 *
 * Provides OS-level process containment and privilege isolation without artificially
 * constraining AI model reasoning, token budgets, or computational throughput:
 *   - Windows: CreateRestrictedToken (DISABLE_MAX_PRIVILEGE) + Low Integrity (S-1-16-4096)
 *              + CreateProcessAsUserW(CREATE_SUSPENDED) + Win32 Job Objects (Zero-TOCTOU).
 *   - Linux:   async-signal-safe fork/execve + setpgid + setrlimit (AS/CPU/NPROC/CORE=0)
 *              + PR_SET_NO_NEW_PRIVS + seccomp-bpf syscall filter + poll() draining.
 *
 * Licensed under MPL-2.0
 */

#ifndef _WIN32
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#endif

#include "w1_sandbox.h"
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef W1_SANDBOX_BUILD_STAMP
#define W1_SANDBOX_BUILD_STAMP "dev"
#endif

/* Default hard capture ceiling (64 MB) to protect parent host RAM from runaway stdout floods */
#define W1_MAX_CAPTURE_BYTES (64ULL * 1024ULL * 1024ULL)

W1_EXPORT uint32_t w1_sandbox_abi_version(void) {
    return W1_SANDBOX_ABI_VERSION;
}

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <psapi.h>
#include <sddl.h>

static wchar_t* utf8_to_wide(const char* str) {
    if (!str) return NULL;
    int len = MultiByteToWideChar(CP_UTF8, 0, str, -1, NULL, 0);
    if (len <= 0) return NULL;
    wchar_t* wbuf = (wchar_t*)malloc((size_t)len * sizeof(wchar_t));
    if (!wbuf) return NULL;
    if (MultiByteToWideChar(CP_UTF8, 0, str, -1, wbuf, len) == 0) {
        free(wbuf);
        return NULL;
    }
    return wbuf;
}

/* Creates a primary restricted token with DISABLE_MAX_PRIVILEGE and Low Mandatory Integrity (S-1-16-4096). */
static HANDLE create_low_integrity_token(void) {
    HANDLE hProcToken = NULL;
    HANDLE hRestricted = NULL;
    PSID pLowSid = NULL;

    DWORD desired = TOKEN_DUPLICATE | TOKEN_ASSIGN_PRIMARY | TOKEN_QUERY | TOKEN_ADJUST_DEFAULT;
    if (!OpenProcessToken(GetCurrentProcess(), desired, &hProcToken)) {
        return NULL;
    }

    if (!CreateRestrictedToken(
            hProcToken,
            DISABLE_MAX_PRIVILEGE,
            0, NULL,
            0, NULL,
            0, NULL,
            &hRestricted)) {
        CloseHandle(hProcToken);
        return NULL;
    }
    CloseHandle(hProcToken);

    /* Low Mandatory Integrity Level SID: S-1-16-4096 (enforces NO_WRITE_UP against Medium/High objects) */
    if (!ConvertStringSidToSidW(L"S-1-16-4096", &pLowSid)) {
        CloseHandle(hRestricted);
        return NULL;
    }

    TOKEN_MANDATORY_LABEL tml;
    ZeroMemory(&tml, sizeof(tml));
    tml.Label.Attributes = SE_GROUP_INTEGRITY;
    tml.Label.Sid = pLowSid;

    DWORD tml_size = (DWORD)(sizeof(TOKEN_MANDATORY_LABEL) + GetLengthSid(pLowSid));
    BOOL ok = SetTokenInformation(hRestricted, TokenIntegrityLevel, &tml, tml_size);
    LocalFree(pLowSid);

    if (!ok) {
        CloseHandle(hRestricted);
        return NULL;
    }
    return hRestricted;
}

static void drain_pipe(
    HANDLE hPipe,
    char** pBuffer,
    size_t* pTotalLen,
    size_t* pCapacity,
    size_t max_capture,
    int32_t* pTruncated
) {
    if (!hPipe || !pBuffer || !pTotalLen || !pCapacity) return;
    DWORD bytesAvail = 0;
    while (PeekNamedPipe(hPipe, NULL, 0, NULL, &bytesAvail, NULL) && bytesAvail > 0) {
        char chunk[8192];
        DWORD toRead = (bytesAvail < sizeof(chunk)) ? bytesAvail : sizeof(chunk);
        DWORD bytesRead = 0;
        if (!ReadFile(hPipe, chunk, toRead, &bytesRead, NULL) || bytesRead == 0) {
            break;
        }

        /* Keep draining pipe to avoid child deadlock, but enforce capture cap and flag truncation */
        if (*pTotalLen >= max_capture) {
            if (pTruncated) *pTruncated = 1;
            continue;
        }

        size_t remaining = max_capture - *pTotalLen;
        size_t copyLen = ((size_t)bytesRead <= remaining) ? (size_t)bytesRead : remaining;
        if ((size_t)bytesRead > remaining && pTruncated) {
            *pTruncated = 1;
        }
        size_t needed = *pTotalLen + copyLen + 1;

        if (needed > *pCapacity) {
            size_t new_cap = (*pCapacity < 16384) ? 16384 : (*pCapacity * 2);
            while (new_cap < needed) {
                new_cap *= 2;
            }
            if (new_cap > max_capture + 1) {
                new_cap = max_capture + 1;
            }
            char* new_buf = (char*)realloc(*pBuffer, new_cap);
            if (!new_buf) {
                if (pTruncated) *pTruncated = 1;
                continue;
            }
            *pBuffer = new_buf;
            *pCapacity = new_cap;
        }

        memcpy(*pBuffer + *pTotalLen, chunk, copyLen);
        *pTotalLen += copyLen;
        (*pBuffer)[*pTotalLen] = '\0';
    }
}

W1_EXPORT W1SandboxResult* w1_sandbox_execute(const char* command, const W1SandboxConfig* config) {
    if (!command) return NULL;

    W1SandboxResult* res = (W1SandboxResult*)calloc(1, sizeof(W1SandboxResult));
    if (!res) return NULL;

    res->exit_code = -1;
    res->timed_out = 0;
    res->memory_exceeded = 0;
    res->truncated = 0;
    res->stdout_buffer = (char*)calloc(1, sizeof(char));
    res->stderr_buffer = (char*)calloc(1, sizeof(char));
    if (!res->stdout_buffer || !res->stderr_buffer) {
        if (res->stdout_buffer) free(res->stdout_buffer);
        if (res->stderr_buffer) free(res->stderr_buffer);
        free(res);
        return NULL;
    }
    size_t stdout_cap = 1;
    size_t stderr_cap = 1;
    size_t max_capture = (config && config->max_capture_bytes > 0 && config->max_capture_bytes <= W1_MAX_CAPTURE_BYTES)
        ? (size_t)config->max_capture_bytes
        : (size_t)W1_MAX_CAPTURE_BYTES;
    int drop_privs = (config == NULL) ? 1 : (config->drop_privileges != 0);

    // Security attributes for pipes
    SECURITY_ATTRIBUTES sa;
    ZeroMemory(&sa, sizeof(sa));
    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;
    sa.lpSecurityDescriptor = NULL;

    HANDLE hStdOutRead = NULL, hStdOutWrite = NULL;
    HANDLE hStdErrRead = NULL, hStdErrWrite = NULL;

    if (!CreatePipe(&hStdOutRead, &hStdOutWrite, &sa, 0)) {
        res->exit_code = -2;
        return res;
    }
    SetHandleInformation(hStdOutRead, HANDLE_FLAG_INHERIT, 0);

    if (!CreatePipe(&hStdErrRead, &hStdErrWrite, &sa, 0)) {
        CloseHandle(hStdOutRead);
        CloseHandle(hStdOutWrite);
        res->exit_code = -2;
        return res;
    }
    SetHandleInformation(hStdErrRead, HANDLE_FLAG_INHERIT, 0);

    // Create Win32 Job Object for non-constraining containment
    HANDLE hJob = CreateJobObject(NULL, NULL);
    if (hJob) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli;
        ZeroMemory(&jeli, sizeof(jeli));
        /* Note: JOB_OBJECT_LIMIT_BREAKAWAY_OK is intentionally omitted so children/grandchildren cannot escape */
        jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;

        if (config && config->memory_limit_bytes > 0) {
            jeli.ProcessMemoryLimit = (SIZE_T)config->memory_limit_bytes;
            jeli.JobMemoryLimit = (SIZE_T)config->memory_limit_bytes;
            jeli.BasicLimitInformation.LimitFlags |= (JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_JOB_MEMORY);
        }

        if (config && config->max_processes > 0) {
            jeli.BasicLimitInformation.ActiveProcessLimit = config->max_processes;
            jeli.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS;
        }

        SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, &jeli, sizeof(jeli));
    }

    HANDLE hLowToken = NULL;
    if (drop_privs) {
        hLowToken = create_low_integrity_token();
        if (!hLowToken) {
            /* Fail-closed: never silently fall back to full privileges when drop_privileges is requested */
            CloseHandle(hStdOutRead); CloseHandle(hStdOutWrite);
            CloseHandle(hStdErrRead); CloseHandle(hStdErrWrite);
            if (hJob) CloseHandle(hJob);
            res->exit_code = -4;
            return res;
        }
    }

    STARTUPINFOW si;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.lpDesktop = (wchar_t*)L"";
    si.dwFlags |= STARTF_USESTDHANDLES;
    si.hStdOutput = hStdOutWrite;
    si.hStdError = hStdErrWrite;
    si.hStdInput = NULL;

    PROCESS_INFORMATION pi;
    ZeroMemory(&pi, sizeof(pi));

    // UTF-8 -> UTF-16 conversion for Unicode-safe CreateProcessW / CreateProcessAsUserW
    wchar_t* wcmd_buf = utf8_to_wide(command);
    if (!wcmd_buf) {
        CloseHandle(hStdOutRead); CloseHandle(hStdOutWrite);
        CloseHandle(hStdErrRead); CloseHandle(hStdErrWrite);
        if (hLowToken) CloseHandle(hLowToken);
        if (hJob) CloseHandle(hJob);
        free(res->stdout_buffer);
        free(res->stderr_buffer);
        free(res);
        return NULL;
    }

    wchar_t* wcwd = NULL;
    if (config && config->working_dir && strlen(config->working_dir) > 0) {
        wcwd = utf8_to_wide(config->working_dir);
    }

    DWORD creation_flags = CREATE_SUSPENDED | CREATE_NO_WINDOW;
    if (config && config->unconstrained_cpu) {
        creation_flags |= NORMAL_PRIORITY_CLASS;
    }

    ULONGLONG t_start = GetTickCount64();

    BOOL created = FALSE;
    if (hLowToken) {
        created = CreateProcessAsUserW(
            hLowToken,
            NULL,
            wcmd_buf,
            NULL,
            NULL,
            TRUE,
            creation_flags,
            NULL,
            wcwd,
            &si,
            &pi
        );
        CloseHandle(hLowToken);
        hLowToken = NULL;
    } else {
        created = CreateProcessW(
            NULL,
            wcmd_buf,
            NULL,
            NULL,
            TRUE,
            creation_flags,
            NULL,
            wcwd,
            &si,
            &pi
        );
    }

    free(wcmd_buf);
    if (wcwd) free(wcwd);
    CloseHandle(hStdOutWrite);
    CloseHandle(hStdErrWrite);

    if (!created) {
        CloseHandle(hStdOutRead);
        CloseHandle(hStdErrRead);
        if (hJob) CloseHandle(hJob);
        res->exit_code = (int32_t)GetLastError();
        return res;
    }

    /* Zero-TOCTOU Job containment invariant:
     * 1. Process was created with CREATE_SUSPENDED (zero user instructions executed).
     * 2. JOB_OBJECT_LIMIT_BREAKAWAY_OK is NOT set, so child/grandchild processes cannot escape.
     * 3. Fail-closed: if AssignProcessToJobObject fails, terminate before ResumeThread. */
    if (!hJob || !AssignProcessToJobObject(hJob, pi.hProcess)) {
        TerminateProcess(pi.hProcess, 1);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        if (hJob) CloseHandle(hJob);
        CloseHandle(hStdOutRead);
        CloseHandle(hStdErrRead);
        res->exit_code = -3;
        return res;
    }

    ResumeThread(pi.hThread);
    CloseHandle(pi.hThread);

    // Non-blocking concurrent pipe draining loop to prevent Windows pipe buffer deadlock
    DWORD timeout = (config && config->timeout_ms > 0) ? config->timeout_ms : INFINITE;
    DWORD wait_res = WAIT_TIMEOUT;
    size_t total_stdout = 0;
    size_t total_stderr = 0;

    while (1) {
        drain_pipe(hStdOutRead, &res->stdout_buffer, &total_stdout, &stdout_cap, max_capture, &res->truncated);
        drain_pipe(hStdErrRead, &res->stderr_buffer, &total_stderr, &stderr_cap, max_capture, &res->truncated);

        ULONGLONG current_time = GetTickCount64();
        if (timeout != INFINITE && (current_time - t_start) >= timeout) {
            wait_res = WAIT_TIMEOUT;
            break;
        }

        DWORD chunk_wait = 15; // 15ms time slice
        if (timeout != INFINITE) {
            DWORD remaining = (DWORD)(timeout - (current_time - t_start));
            if (chunk_wait > remaining) chunk_wait = remaining;
        }

        DWORD r = WaitForSingleObject(pi.hProcess, chunk_wait);
        if (r == WAIT_OBJECT_0) {
            wait_res = WAIT_OBJECT_0;
            break;
        } else if (r != WAIT_TIMEOUT) {
            wait_res = r;
            break;
        }
    }

    // Final post-execution drain of all remaining bytes
    drain_pipe(hStdOutRead, &res->stdout_buffer, &total_stdout, &stdout_cap, max_capture, &res->truncated);
    drain_pipe(hStdErrRead, &res->stderr_buffer, &total_stderr, &stderr_cap, max_capture, &res->truncated);

    ULONGLONG t_end = GetTickCount64();
    res->elapsed_ms = (uint64_t)(t_end - t_start);
    res->stdout_len = (uint64_t)total_stdout;
    res->stderr_len = (uint64_t)total_stderr;

    if (wait_res == WAIT_TIMEOUT) {
        res->timed_out = 1;
        res->exit_code = 124; // Standard POSIX/GNU timeout exit code
        if (hJob) {
            TerminateJobObject(hJob, 124);
        } else {
            TerminateProcess(pi.hProcess, 124);
        }
    } else {
        DWORD exitCode = 0;
        GetExitCodeProcess(pi.hProcess, &exitCode);
        res->exit_code = (int32_t)exitCode;
    }

    // Capture peak memory metrics from Job Object
    if (hJob) {
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION jeli_out;
        ZeroMemory(&jeli_out, sizeof(jeli_out));
        if (QueryInformationJobObject(hJob, JobObjectExtendedLimitInformation, &jeli_out, sizeof(jeli_out), NULL)) {
            res->peak_memory_bytes = (uint64_t)jeli_out.PeakProcessMemoryUsed;
            if (config && config->memory_limit_bytes > 0 && res->peak_memory_bytes >= config->memory_limit_bytes) {
                res->memory_exceeded = 1;
            }
        }
        CloseHandle(hJob);
    }

    CloseHandle(pi.hProcess);
    CloseHandle(hStdOutRead);
    CloseHandle(hStdErrRead);

    return res;
}

W1_EXPORT void w1_sandbox_free_result(W1SandboxResult* result) {
    if (!result) return;
    if (result->stdout_buffer) free(result->stdout_buffer);
    if (result->stderr_buffer) free(result->stderr_buffer);
    free(result);
}

W1_EXPORT char* w1_sandbox_diagnose(void) {
    char buf[640];
    snprintf(
        buf,
        sizeof(buf),
        "{\"platform\":\"windows\",\"backend\":\"win32_job_objects\",\"abi_version\":%u,\"build_stamp\":\"%s\",\"toctou_suspended_attach\":true,\"privilege_drop_supported\":true,\"low_integrity_sid\":\"S-1-16-4096\",\"unconstrained_compute\":true,\"memory_containment\":true,\"forkbomb_guard\":true,\"max_capture_bytes\":%llu}",
        (unsigned)W1_SANDBOX_ABI_VERSION,
        W1_SANDBOX_BUILD_STAMP,
        (unsigned long long)W1_MAX_CAPTURE_BYTES
    );
    return _strdup(buf);
}

W1_EXPORT void w1_sandbox_free_string(char* str) {
    if (str) free(str);
}

#else
/* ============================================================================
 * POSIX / Linux Native Sandbox Core
 * Strictly async-signal-safe between fork() and execve().
 * ============================================================================ */
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/time.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#if defined(__linux__)
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#endif

/* Safe minimum virtual address space ceiling (512 MiB) so 64-bit Python + glibc
 * mmap arenas and shared libraries never fail virtual reservation on Linux. */
#define W1_LINUX_MIN_AS_BYTES (512ULL * 1024ULL * 1024ULL)

static void clamp_rlimit_to_hard(int resource, struct rlimit* rl) {
    struct rlimit cur;
    if (getrlimit(resource, &cur) == 0 && cur.rlim_max != RLIM_INFINITY) {
        if (rl->rlim_max == RLIM_INFINITY || rl->rlim_max > cur.rlim_max) {
            rl->rlim_max = cur.rlim_max;
        }
        if (rl->rlim_cur == RLIM_INFINITY || rl->rlim_cur > rl->rlim_max) {
            rl->rlim_cur = rl->rlim_max;
        }
    }
}

extern char** environ;

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static void drain_fd_nonblock(
    int fd,
    char** pBuffer,
    size_t* pTotalLen,
    size_t* pCapacity,
    size_t max_capture,
    int32_t* pTruncated,
    int* pClosed
) {
    if (fd < 0 || *pClosed) return;
    char chunk[8192];
    while (1) {
        ssize_t n = read(fd, chunk, sizeof(chunk));
        if (n > 0) {
            if (*pTotalLen >= max_capture) {
                if (pTruncated) *pTruncated = 1;
                continue;
            }
            size_t remaining = max_capture - *pTotalLen;
            size_t copyLen = ((size_t)n <= remaining) ? (size_t)n : remaining;
            if ((size_t)n > remaining && pTruncated) {
                *pTruncated = 1;
            }
            size_t needed = *pTotalLen + copyLen + 1;
            if (needed > *pCapacity) {
                size_t new_cap = (*pCapacity < 16384) ? 16384 : (*pCapacity * 2);
                while (new_cap < needed) new_cap *= 2;
                if (new_cap > max_capture + 1) new_cap = max_capture + 1;
                char* new_buf = (char*)realloc(*pBuffer, new_cap);
                if (!new_buf) {
                    if (pTruncated) *pTruncated = 1;
                    continue;
                }
                *pBuffer = new_buf;
                *pCapacity = new_cap;
            }
            memcpy(*pBuffer + *pTotalLen, chunk, copyLen);
            *pTotalLen += copyLen;
            (*pBuffer)[*pTotalLen] = '\0';
        } else if (n == 0) {
            *pClosed = 1;
            break;
        } else {
            if (errno == EINTR) continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) break;
            *pClosed = 1;
            break;
        }
    }
}

#if defined(__linux__) && (defined(__x86_64__) || defined(__aarch64__))
#if defined(__x86_64__)
#define W1_SECCOMP_ARCH AUDIT_ARCH_X86_64
#elif defined(__aarch64__)
#define W1_SECCOMP_ARCH AUDIT_ARCH_AARCH64
#endif

#define W1_DENY_SYSCALL(nr) \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)(nr), 0, 1), \
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA))

/* Pre-built static BPF filter table: zero heap allocation after fork() */
static struct sock_filter W1_SECCOMP_FILTER[] = {
    /* Verify syscall ABI architecture */
    BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, arch)),
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, W1_SECCOMP_ARCH, 1, 0),
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),

    /* Load syscall number */
    BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)),

    /* Block dangerous kernel/debugging/namespace-escape syscalls with EPERM */
#ifdef __NR_ptrace
    W1_DENY_SYSCALL(__NR_ptrace),
#endif
#ifdef __NR_mount
    W1_DENY_SYSCALL(__NR_mount),
#endif
#ifdef __NR_umount2
    W1_DENY_SYSCALL(__NR_umount2),
#endif
#ifdef __NR_bpf
    W1_DENY_SYSCALL(__NR_bpf),
#endif
#ifdef __NR_kexec_load
    W1_DENY_SYSCALL(__NR_kexec_load),
#endif
#ifdef __NR_init_module
    W1_DENY_SYSCALL(__NR_init_module),
#endif
#ifdef __NR_finit_module
    W1_DENY_SYSCALL(__NR_finit_module),
#endif
#ifdef __NR_reboot
    W1_DENY_SYSCALL(__NR_reboot),
#endif
#ifdef __NR_userfaultfd
    W1_DENY_SYSCALL(__NR_userfaultfd),
#endif
#ifdef __NR_keyctl
    W1_DENY_SYSCALL(__NR_keyctl),
#endif

    /* Allow all normal POSIX/Python syscalls */
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
};
#define W1_HAS_SECCOMP_BPF 1
#else
#define W1_HAS_SECCOMP_BPF 0
#endif

W1_EXPORT W1SandboxResult* w1_sandbox_execute(const char* command, const W1SandboxConfig* config) {
    if (!command) return NULL;

    W1SandboxResult* res = (W1SandboxResult*)calloc(1, sizeof(W1SandboxResult));
    if (!res) return NULL;

    res->exit_code = -1;
    res->timed_out = 0;
    res->memory_exceeded = 0;
    res->truncated = 0;
    res->stdout_buffer = (char*)calloc(1, sizeof(char));
    res->stderr_buffer = (char*)calloc(1, sizeof(char));
    if (!res->stdout_buffer || !res->stderr_buffer) {
        if (res->stdout_buffer) free(res->stdout_buffer);
        if (res->stderr_buffer) free(res->stderr_buffer);
        free(res);
        return NULL;
    }

    size_t stdout_cap = 1;
    size_t stderr_cap = 1;
    size_t max_capture = (config && config->max_capture_bytes > 0 && config->max_capture_bytes <= W1_MAX_CAPTURE_BYTES)
        ? (size_t)config->max_capture_bytes
        : (size_t)W1_MAX_CAPTURE_BYTES;
    int drop_privs = (config == NULL) ? 1 : (config->drop_privileges != 0);

    int out_pipe[2] = {-1, -1};
    int err_pipe[2] = {-1, -1};
    if (pipe(out_pipe) != 0) {
        res->exit_code = -2;
        return res;
    }
    if (pipe(err_pipe) != 0) {
        close(out_pipe[0]); close(out_pipe[1]);
        res->exit_code = -2;
        return res;
    }

    /* Prepare ALL data structures BEFORE fork() to preserve strict async-signal-safety in child */
    const char* cwd = (config && config->working_dir && config->working_dir[0] != '\0')
        ? config->working_dir
        : NULL;

    char* cmd_copy = strdup(command);
    if (!cmd_copy) {
        close(out_pipe[0]); close(out_pipe[1]);
        close(err_pipe[0]); close(err_pipe[1]);
        free(res->stdout_buffer);
        free(res->stderr_buffer);
        free(res);
        return NULL;
    }
    char sh_path[] = "/bin/sh";
    char sh_flag[] = "-c";
    char* exec_argv[4] = { sh_path, sh_flag, cmd_copy, NULL };
    char** exec_envp = environ;

    struct rlimit rl_core = { 0, 0 };
    clamp_rlimit_to_hard(RLIMIT_CORE, &rl_core);

    int apply_as = (config && config->memory_limit_bytes > 0);
    uint64_t as_bytes = apply_as ? config->memory_limit_bytes : 0ULL;
    if (apply_as && as_bytes < W1_LINUX_MIN_AS_BYTES) {
        as_bytes = W1_LINUX_MIN_AS_BYTES;
    }
    struct rlimit rl_as = {
        apply_as ? (rlim_t)as_bytes : RLIM_INFINITY,
        apply_as ? (rlim_t)as_bytes : RLIM_INFINITY
    };
    if (apply_as) clamp_rlimit_to_hard(RLIMIT_AS, &rl_as);

    int apply_cpu = (config && config->timeout_ms > 0);
    rlim_t cpu_secs = apply_cpu ? (rlim_t)((config->timeout_ms + 999U) / 1000U + 2U) : RLIM_INFINITY;
    struct rlimit rl_cpu = { cpu_secs, cpu_secs + 1 };
    if (apply_cpu) clamp_rlimit_to_hard(RLIMIT_CPU, &rl_cpu);

    int apply_nproc = (config && config->max_processes > 0);
    /* Clamp NPROC floor to 256 so existing per-UID runner processes do not block execve */
    rlim_t nproc_val = apply_nproc ? (rlim_t)(config->max_processes < 256U ? 256U : config->max_processes) : RLIM_INFINITY;
    struct rlimit rl_nproc = { nproc_val, nproc_val };
#ifdef RLIMIT_NPROC
    if (apply_nproc) clamp_rlimit_to_hard(RLIMIT_NPROC, &rl_nproc);
#endif

#if W1_HAS_SECCOMP_BPF
    struct sock_fprog bpf_prog;
    bpf_prog.len = (unsigned short)(sizeof(W1_SECCOMP_FILTER) / sizeof(W1_SECCOMP_FILTER[0]));
    bpf_prog.filter = W1_SECCOMP_FILTER;
#else
    (void)drop_privs;
#endif

    uint64_t t_start = monotonic_ms();
    pid_t pid = fork();
    if (pid < 0) {
        free(cmd_copy);
        close(out_pipe[0]); close(out_pipe[1]);
        close(err_pipe[0]); close(err_pipe[1]);
        res->exit_code = -2;
        return res;
    }

    if (pid == 0) {
        /* ====== CHILD PROCESS: ASYNC-SIGNAL-SAFE SYSCALLS ONLY ====== */
        (void)setpgid(0, 0);
        if (dup2(out_pipe[1], STDOUT_FILENO) < 0) _exit(126);
        if (dup2(err_pipe[1], STDERR_FILENO) < 0) _exit(126);
        close(out_pipe[0]); close(out_pipe[1]);
        close(err_pipe[0]); close(err_pipe[1]);

        if (cwd != NULL) {
            if (chdir(cwd) != 0) _exit(126);
        }

        (void)setrlimit(RLIMIT_CORE, &rl_core);
        if (apply_as) (void)setrlimit(RLIMIT_AS, &rl_as);
        if (apply_cpu) (void)setrlimit(RLIMIT_CPU, &rl_cpu);
#ifdef RLIMIT_NPROC
        if (apply_nproc) (void)setrlimit(RLIMIT_NPROC, &rl_nproc);
#endif

#if defined(__linux__)
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
            _exit(125);
        }
#if W1_HAS_SECCOMP_BPF
        if (drop_privs) {
            if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &bpf_prog) != 0) {
                _exit(125);
            }
        }
#endif
#endif

        execve(sh_path, exec_argv, exec_envp);
        _exit(127);
    }

    /* ====== PARENT PROCESS ====== */
    (void)setpgid(pid, pid);
    free(cmd_copy);
    close(out_pipe[1]);
    close(err_pipe[1]);

    fcntl(out_pipe[0], F_SETFL, fcntl(out_pipe[0], F_GETFL, 0) | O_NONBLOCK);
    fcntl(err_pipe[0], F_SETFL, fcntl(err_pipe[0], F_GETFL, 0) | O_NONBLOCK);

    uint64_t timeout_ms = (config && config->timeout_ms > 0) ? (uint64_t)config->timeout_ms : 0ULL;
    size_t total_stdout = 0;
    size_t total_stderr = 0;
    int out_closed = 0;
    int err_closed = 0;
    int child_reaped = 0;
    int status = 0;
    struct rusage ru;
    memset(&ru, 0, sizeof(ru));

    while (1) {
        struct pollfd fds[2];
        fds[0].fd = out_closed ? -1 : out_pipe[0];
        fds[0].events = POLLIN;
        fds[1].fd = err_closed ? -1 : err_pipe[0];
        fds[1].events = POLLIN;

        int poll_ms = 15;
        if (timeout_ms > 0) {
            uint64_t now = monotonic_ms();
            if (now - t_start >= timeout_ms) {
                res->timed_out = 1;
                res->exit_code = 124;
                kill(-pid, SIGKILL);
                kill(pid, SIGKILL);
                break;
            }
            uint64_t rem = timeout_ms - (now - t_start);
            if ((uint64_t)poll_ms > rem) poll_ms = (int)rem;
        }

        poll(fds, 2, poll_ms);
        drain_fd_nonblock(out_pipe[0], &res->stdout_buffer, &total_stdout, &stdout_cap, max_capture, &res->truncated, &out_closed);
        drain_fd_nonblock(err_pipe[0], &res->stderr_buffer, &total_stderr, &stderr_cap, max_capture, &res->truncated, &err_closed);

        if (!child_reaped) {
            pid_t w = wait4(pid, &status, WNOHANG, &ru);
            if (w == pid) {
                child_reaped = 1;
            }
        }
        if (child_reaped && out_closed && err_closed) {
            break;
        }
    }

    if (!child_reaped) {
        wait4(pid, &status, 0, &ru);
    }
    drain_fd_nonblock(out_pipe[0], &res->stdout_buffer, &total_stdout, &stdout_cap, max_capture, &res->truncated, &out_closed);
    drain_fd_nonblock(err_pipe[0], &res->stderr_buffer, &total_stderr, &stderr_cap, max_capture, &res->truncated, &err_closed);

    close(out_pipe[0]);
    close(err_pipe[0]);

    res->elapsed_ms = monotonic_ms() - t_start;
    res->stdout_len = (uint64_t)total_stdout;
    res->stderr_len = (uint64_t)total_stderr;
#if defined(__APPLE__)
    res->peak_memory_bytes = (uint64_t)ru.ru_maxrss;
#else
    res->peak_memory_bytes = (uint64_t)ru.ru_maxrss * 1024ULL;
#endif
    if (config && config->memory_limit_bytes > 0 && res->peak_memory_bytes >= config->memory_limit_bytes) {
        res->memory_exceeded = 1;
    }

    if (!res->timed_out) {
        if (WIFEXITED(status)) {
            res->exit_code = WEXITSTATUS(status);
        } else if (WIFSIGNALED(status)) {
            res->exit_code = 128 + WTERMSIG(status);
        }
    }

    return res;
}

W1_EXPORT void w1_sandbox_free_result(W1SandboxResult* result) {
    if (!result) return;
    if (result->stdout_buffer) free(result->stdout_buffer);
    if (result->stderr_buffer) free(result->stderr_buffer);
    free(result);
}

W1_EXPORT char* w1_sandbox_diagnose(void) {
    char buf[640];
#if W1_HAS_SECCOMP_BPF
    snprintf(
        buf,
        sizeof(buf),
        "{\"platform\":\"linux\",\"backend\":\"posix_fork_seccomp\",\"abi_version\":%u,\"build_stamp\":\"%s\",\"native_execute_supported\":true,\"privilege_drop_supported\":true,\"seccomp_bpf\":true,\"no_new_privs\":true,\"unconstrained_compute\":true,\"memory_containment\":true,\"forkbomb_guard\":true,\"max_capture_bytes\":%llu}",
        (unsigned)W1_SANDBOX_ABI_VERSION,
        W1_SANDBOX_BUILD_STAMP,
        (unsigned long long)W1_MAX_CAPTURE_BYTES
    );
#else
    snprintf(
        buf,
        sizeof(buf),
        "{\"platform\":\"posix\",\"backend\":\"posix_fork_rlimit\",\"abi_version\":%u,\"build_stamp\":\"%s\",\"native_execute_supported\":true,\"privilege_drop_supported\":false,\"seccomp_bpf\":false,\"unconstrained_compute\":true,\"memory_containment\":true,\"forkbomb_guard\":true,\"max_capture_bytes\":%llu}",
        (unsigned)W1_SANDBOX_ABI_VERSION,
        W1_SANDBOX_BUILD_STAMP,
        (unsigned long long)W1_MAX_CAPTURE_BYTES
    );
#endif
    return strdup(buf);
}

W1_EXPORT void w1_sandbox_free_string(char* str) {
    if (str) free(str);
}
#endif
