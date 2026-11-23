/**
 * W1™ NEXUS — Native C Aerospace Sandbox Core (w1_sandbox.c)
 * 
 * Provides aerospace-grade process isolation without artificially constraining
 * AI model reasoning, token budgets, or computational throughput.
 * 
 * Licensed under MPL-2.0
 */

#include "w1_sandbox.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef W1_SANDBOX_BUILD_STAMP
#define W1_SANDBOX_BUILD_STAMP "dev"
#endif

W1_EXPORT uint32_t w1_sandbox_abi_version(void) {
    return W1_SANDBOX_ABI_VERSION;
}

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <psapi.h>

/* Default hard capture ceiling (64 MB) to protect parent host RAM from runaway stdout floods */
#define W1_MAX_CAPTURE_BYTES (64ULL * 1024ULL * 1024ULL)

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
                continue; /* Drop excess on OOM while continuing to drain pipe */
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
        jeli.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;

        // Apply memory ceiling only if explicitly configured (default: unconstrained / 4GB)
        if (config && config->memory_limit_bytes > 0) {
            jeli.ProcessMemoryLimit = (SIZE_T)config->memory_limit_bytes;
            jeli.JobMemoryLimit = (SIZE_T)config->memory_limit_bytes;
            jeli.BasicLimitInformation.LimitFlags |= (JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_JOB_MEMORY);
        }

        // Apply process ceiling (prevents runaway fork-bombs, allows normal multitasking)
        if (config && config->max_processes > 0) {
            jeli.BasicLimitInformation.ActiveProcessLimit = config->max_processes;
            jeli.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_ACTIVE_PROCESS;
        }

        SetInformationJobObject(hJob, JobObjectExtendedLimitInformation, &jeli, sizeof(jeli));
    }

    STARTUPINFOW si;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    si.dwFlags |= STARTF_USESTDHANDLES;
    si.hStdOutput = hStdOutWrite;
    si.hStdError = hStdErrWrite;
    si.hStdInput = NULL;

    PROCESS_INFORMATION pi;
    ZeroMemory(&pi, sizeof(pi));

    // UTF-8 -> UTF-16 conversion for Unicode-safe CreateProcessW (handles paths like 'W1™ NEXUS')
    wchar_t* wcmd_buf = utf8_to_wide(command);
    if (!wcmd_buf) {
        CloseHandle(hStdOutRead); CloseHandle(hStdOutWrite);
        CloseHandle(hStdErrRead); CloseHandle(hStdErrWrite);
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

    DWORD creation_flags = CREATE_SUSPENDED;
    if (config && config->unconstrained_cpu) {
        creation_flags |= NORMAL_PRIORITY_CLASS;
    }

    ULONGLONG t_start = GetTickCount64();

    BOOL created = CreateProcessW(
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
    char buf[512];
    snprintf(
        buf,
        sizeof(buf),
        "{\"platform\":\"windows\",\"backend\":\"win32_job_objects\",\"abi_version\":%u,\"build_stamp\":\"%s\",\"toctou_suspended_attach\":true,\"unconstrained_compute\":true,\"memory_containment\":true,\"forkbomb_guard\":true,\"max_capture_bytes\":%llu}",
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
// POSIX Fallback implementation for Linux/macOS
#include <unistd.h>
#include <sys/wait.h>
#include <sys/resource.h>
#include <sys/time.h>

W1_EXPORT W1SandboxResult* w1_sandbox_execute(const char* command, const W1SandboxConfig* config) {
    (void)command;
    (void)config;
    /* Fail explicitly on POSIX until native fork/exec/rlimit execution is implemented,
     * allowing native_sandbox.py to fall back safely to Python subprocess execution. */
    return NULL;
}

W1_EXPORT void w1_sandbox_free_result(W1SandboxResult* result) {
    if (!result) return;
    if (result->stdout_buffer) free(result->stdout_buffer);
    if (result->stderr_buffer) free(result->stderr_buffer);
    free(result);
}

W1_EXPORT char* w1_sandbox_diagnose(void) {
    char buf[512];
    snprintf(
        buf,
        sizeof(buf),
        "{\"platform\":\"posix\",\"backend\":\"unimplemented_fallback_to_python\",\"abi_version\":%u,\"build_stamp\":\"%s\",\"native_execute_supported\":false,\"unconstrained_compute\":true}",
        (unsigned)W1_SANDBOX_ABI_VERSION,
        W1_SANDBOX_BUILD_STAMP
    );
    return strdup(buf);
}

W1_EXPORT void w1_sandbox_free_string(char* str) {
    if (str) free(str);
}
#endif
