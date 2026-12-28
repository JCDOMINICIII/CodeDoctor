import glob
import locale
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time


# ==========================================
# KEEPING SECRETS AWAY FROM USER CODE
# ==========================================

# User code only receives these variables. Anything else,
# such as GEMINI_API_KEY, is never passed on.
SAFE_ENV_NAMES = {
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "LANG",
    "LC_ALL",
}

# Restricted accounts created in the Dockerfile. Each program that
# is running has one to itself, so programs can't touch each other
# and everything an account is running can be stopped at once.
RUNNER_USERS = ["coderunner1", "coderunner2"]


# ==========================================
# LIMITS
# ==========================================

# The server has 512 MB, and CodeDoctor itself needs about 80.
MAX_MEMORY_MB = 200

# Programs and threads one run may have at the same time.
MAX_PROCESSES = 128

MAX_FILE_BYTES = 20_000_000
MAX_OUTPUT_BYTES = 100_000

# How long to wait for another program to finish.
MAX_WAIT_SECONDS = 15

_free_users = queue.Queue()

for _user in RUNNER_USERS:
    _free_users.put(_user)

# The account used by the current request.
_current = threading.local()


class ServerBusy(Exception):
    """Too many programs are already running."""


def running_as_root():
    return os.name != "nt" and os.geteuid() == 0


def allow_runner(path):
    """
    Give the restricted account access to a temporary
    file or folder. Only needed on the server.
    """

    if running_as_root():
        shutil.chown(path, _current.user, _current.user)


def isolation_options():
    """
    Build the subprocess options that keep user code away
    from the server's secrets.

    On the server, a clean environment is not enough: code
    running as the same user could read the server's own
    environment through /proc. So it runs as another user.
    If that user is missing, this raises and nothing runs.
    """

    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() in SAFE_ENV_NAMES
    }

    options = {
        "env": env,
        "cwd": tempfile.gettempdir(),
    }

    if running_as_root():

        import pwd

        account = pwd.getpwnam(_current.user)

        env["HOME"] = tempfile.gettempdir()

        options["user"] = account.pw_uid
        options["group"] = account.pw_gid
        options["extra_groups"] = []

    return options


def limited(command, options):
    """Add the limits that Linux itself enforces."""

    if "user" not in options:
        return command

    return [
        "prlimit",
        f"--nproc={MAX_PROCESSES}",
        f"--fsize={MAX_FILE_BYTES}",
        "--core=0",
        "--",
        *command
    ]


def running_programs(uid):
    """Memory, in KB, of each program this account is running."""

    programs = []

    for path in glob.glob("/proc/[0-9]*/status"):

        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                status = dict(
                    line.split(":", 1) for line in file if ":" in line
                )

            if (
                int(status["Uid"].split()[0]) != uid
                or status["State"].split()[0] in {"Z", "X"}
            ):
                continue

            # Leaves out files such as shared libraries, which
            # would be counted once for every program.
            programs.append(sum(
                int(status.get(name, "0").split()[0])
                for name in ("RssAnon", "RssShmem")
            ))

        except (OSError, KeyError, ValueError):
            # It finished while we were looking.
            continue

    return programs


def remove_leftover_files():
    """Delete files a program left in the shared folders."""

    if not running_as_root():
        return

    import pwd

    try:
        uid = pwd.getpwnam(_current.user).pw_uid

        for folder in {tempfile.gettempdir(), "/var/tmp", "/dev/shm"}:

            if not os.path.isdir(folder):
                continue

            for entry in list(os.scandir(folder)):

                try:
                    if entry.stat(follow_symlinks=False).st_uid != uid:
                        continue

                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path, ignore_errors=True)
                    else:
                        os.remove(entry.path)

                except OSError:
                    pass

    except Exception as error:
        print("CLEAN UP ERROR:", repr(error))


# ==========================================
# GENERAL PROCESS RUNNER
# ==========================================

def describe_exit(returncode):
    """Explain a failed program that printed no error itself."""

    # Linux reports a crash as a negative signal number.
    if returncode < 0:

        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"signal {-returncode}"

        if name == "SIGSEGV":
            name = "SIGSEGV, segmentation fault"

        if name == "SIGKILL":
            name = "SIGKILL, often because it used too much memory"

        return f"Your program crashed ({name})."

    return f"Your program stopped with exit code {returncode}."


def stop_program(process, options):
    """
    Stop a program and everything it started.

    On the server, even root may not stop another user's
    programs, so a small helper does it as the restricted
    user: "kill -9 -1" means everything that user is running.
    Never raises: the caller must always get a reply.
    """

    try:

        if os.name == "nt":

            if process.poll() is None:

                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    capture_output=True,
                    timeout=5
                )

        elif "user" in options:

            # Repeated in case the program stops the helper first.
            for _ in range(5):

                subprocess.run(
                    ["sh", "-c", "kill -9 -1"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                    **options
                )

                if not running_programs(options["user"]):
                    return

                time.sleep(0.1)

            print("STOP PROGRAM ERROR: something is still running")

        else:

            os.killpg(process.pid, signal.SIGKILL)

    except ProcessLookupError:
        # Everything had already finished.
        pass

    except Exception as error:
        print("STOP PROGRAM ERROR:", repr(error))


def collect_output(stream, chunks, too_much):
    """
    Read what a program prints, up to the limit. Without one,
    an endless print loop would fill the server's memory.
    """

    size = 0

    try:
        while chunk := os.read(stream.fileno(), 65536):

            chunks.append(chunk[:MAX_OUTPUT_BYTES - size])
            size += len(chunk)

            if size > MAX_OUTPUT_BYTES:
                too_much.set()
                return

    except (OSError, ValueError):
        pass


def wait_for(process, options, timeout, too_much):
    """
    Wait for a program to finish. Returns why it must be
    stopped, or an empty string if it finished by itself.
    """

    deadline = time.monotonic() + timeout

    while True:

        try:
            process.wait(timeout=0.1)
            finished = True
        except subprocess.TimeoutExpired:
            finished = False

        if too_much.is_set():
            return (
                "Your program printed too much. "
                "It was stopped after "
                f"{MAX_OUTPUT_BYTES:,} characters."
            )

        if finished:
            return ""

        if time.monotonic() >= deadline:
            return "Execution timed out. Your code took too long to finish."

        if (
            "user" in options
            and sum(running_programs(options["user"])) > MAX_MEMORY_MB * 1024
        ):
            return (
                "Your program used too much memory. "
                f"The limit is {MAX_MEMORY_MB} MB."
            )


def run_process(command, timeout=5):
    """
    Run a command in a separate process and capture
    its output and error.
    """

    try:
        options = isolation_options()

        process = subprocess.Popen(
            limited(command, options),
            # There is no keyboard: a program that asks for input
            # should fail right away instead of waiting.
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Its own group, so it can be stopped with everything
            # it started. Has no effect on Windows.
            start_new_session=True,
            **options
        )

    except FileNotFoundError:
        return {
            "success": False,
            "output": "",
            "error": f"Required runtime or compiler was not found: {command[0]}"
        }

    except Exception as error:
        return {
            "success": False,
            "output": "",
            "error": str(error)
        }

    too_much = threading.Event()
    streams = [(process.stdout, []), (process.stderr, [])]

    readers = [
        threading.Thread(
            target=collect_output,
            args=(stream, chunks, too_much),
            daemon=True
        )
        for stream, chunks in streams
    ]

    problem = ""

    try:
        for reader in readers:
            reader.start()

        problem = wait_for(process, options, timeout, too_much)

    except Exception as error:
        problem = str(error)

    finally:
        # Also after a normal finish, in case the program
        # left something running in the background.
        stop_program(process, options)

        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

        for reader, (stream, _) in zip(readers, streams):

            if reader.ident:
                reader.join(timeout=5)

            if not reader.is_alive():
                stream.close()

    output, error_output = (
        b"".join(chunks)
        .decode(locale.getencoding(), "replace")
        .replace("\r\n", "\n")
        for _, chunks in streams
    )

    # It can finish before the last of its output is read.
    if too_much.is_set() and not problem:
        problem = "Your program printed too much."

    if problem:
        return {
            "success": False,
            # Enough to show what it was printing.
            "output": output[:2000] if too_much.is_set() else "",
            "error": problem
        }

    if process.returncode != 0:
        return {
            "success": False,
            "output": output,
            "error": (
                error_output
                if error_output.strip()
                else describe_exit(process.returncode)
            )
        }

    return {
        "success": True,
        "output": output,
        "error": ""
    }


# ==========================================
# PYTHON
# ==========================================

def run_python_code(code: str):

    temp_file = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".py",
            delete=False,
            encoding="utf-8"
        ) as file:

            file.write(code)
            temp_file = file.name

        allow_runner(temp_file)

        return run_process(
            [
                sys.executable,
                temp_file
            ]
        )

    finally:

        if temp_file and os.path.exists(temp_file):

            try:
                os.remove(temp_file)

            except OSError:
                pass


# ==========================================
# JAVASCRIPT
# ==========================================

def run_javascript_code(code: str):

    node_executable = shutil.which("node")

    if not node_executable:

        return {
            "success": False,
            "output": "",
            "error": "Node.js is not installed or not available in PATH."
        }

    temp_file = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".js",
            delete=False,
            encoding="utf-8"
        ) as file:

            file.write(code)
            temp_file = file.name

        allow_runner(temp_file)

        return run_process(
            [
                node_executable,
                temp_file
            ]
        )

    finally:

        if temp_file and os.path.exists(temp_file):

            try:
                os.remove(temp_file)

            except OSError:
                pass


# ==========================================
# TYPESCRIPT
# ==========================================

def run_typescript_code(code: str):

    # Installed in the Dockerfile. Elsewhere, npx downloads it,
    # which is slower.
    tsx_executable = shutil.which("tsx")
    npx_executable = shutil.which("npx")

    if tsx_executable:
        tsx_command = [tsx_executable]

    elif npx_executable:
        tsx_command = [npx_executable, "--yes", "tsx"]

    else:

        return {
            "success": False,
            "output": "",
            "error": "npx is not installed or not available in PATH."
        }

    temp_file = None

    try:

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".ts",
            delete=False,
            encoding="utf-8"
        ) as file:

            file.write(code)
            temp_file = file.name

        allow_runner(temp_file)

        return run_process(
            [
                *tsx_command,
                temp_file
            ],
            timeout=30
        )

    finally:

        if temp_file and os.path.exists(temp_file):

            try:
                os.remove(temp_file)

            except OSError:
                pass


# ==========================================
# JAVA
# ==========================================

def run_java_code(code: str):

    java_executable = shutil.which("java")
    javac_executable = shutil.which("javac")

    # Diagnostic information for Render/Docker
    print("JAVA:", java_executable)
    print("JAVAC:", javac_executable)

    if not java_executable or not javac_executable:

        return {
            "success": False,
            "output": "",
            "error": "Java JDK is not installed or not available in PATH."
        }

    temp_directory = tempfile.mkdtemp()

    java_file = os.path.join(
        temp_directory,
        "Main.java"
    )

    try:

        # Write Java source
        with open(
            java_file,
            "w",
            encoding="utf-8"
        ) as file:

            file.write(code)

        allow_runner(temp_directory)

        # Compile Java
        compile_result = run_process(
            [
                javac_executable,
                java_file
            ],
            timeout=30
        )

        if not compile_result["success"]:

            return compile_result

        # Run Java
        return run_process(
            [
                java_executable,
                "-cp",
                temp_directory,
                "Main"
            ],
            timeout=5
        )

    finally:

        try:

            for filename in os.listdir(temp_directory):

                file_path = os.path.join(
                    temp_directory,
                    filename
                )

                if os.path.isfile(file_path):

                    os.remove(file_path)

            os.rmdir(temp_directory)

        except Exception:

            pass


# ==========================================
# C++
# ==========================================

def run_cpp_code(code: str):

    # ======================================
    # WINDOWS + MSYS2 UCRT64
    # ======================================

    if os.name == "nt":

        bash_executable = r"C:\msys64\usr\bin\bash.exe"

        if not os.path.exists(bash_executable):

            return {
                "success": False,
                "output": "",
                "error": "MSYS2 Bash was not found."
            }

        with tempfile.TemporaryDirectory() as temp_dir:

            cpp_file = os.path.join(
                temp_dir,
                "main.cpp"
            )

            executable = os.path.join(
                temp_dir,
                "main.exe"
            )

            # Write C++ code
            with open(
                cpp_file,
                "w",
                encoding="utf-8"
            ) as file:

                file.write(code)

            # Convert Windows paths to MSYS2 paths

            cpp_file_msys = cpp_file.replace("\\", "/")
            executable_msys = executable.replace("\\", "/")

            # Convert C:/ to /c/
            if (
                len(cpp_file_msys) >= 2
                and cpp_file_msys[1] == ":"
            ):

                cpp_file_msys = (
                    "/"
                    + cpp_file_msys[0].lower()
                    + cpp_file_msys[2:]
                )

            if (
                len(executable_msys) >= 2
                and executable_msys[1] == ":"
            ):

                executable_msys = (
                    "/"
                    + executable_msys[0].lower()
                    + executable_msys[2:]
                )

            # Compile and run inside MSYS2 UCRT64

            command = (
                "export PATH=/ucrt64/bin:/usr/bin:$PATH && "
                f"g++ '{cpp_file_msys}' "
                f"-o '{executable_msys}' && "
                f"'{executable_msys}'"
            )

            return run_process(
                [
                    bash_executable,
                    "-lc",
                    command
                ],
                timeout=30
            )

    # ======================================
    # LINUX / OTHER SYSTEMS
    # ======================================

    gpp_executable = shutil.which("g++")

    if not gpp_executable:

        return {
            "success": False,
            "output": "",
            "error": "C++ compiler (g++) is not installed or not available in PATH."
        }

    with tempfile.TemporaryDirectory() as temp_dir:

        cpp_file = os.path.join(
            temp_dir,
            "main.cpp"
        )

        executable = os.path.join(
            temp_dir,
            "main"
        )

        # Write C++ code
        with open(
            cpp_file,
            "w",
            encoding="utf-8"
        ) as file:

            file.write(code)

        allow_runner(temp_dir)

        # Compile
        compile_result = run_process(
            [
                gpp_executable,
                cpp_file,
                "-o",
                executable
            ],
            timeout=30
        )

        if not compile_result["success"]:

            return compile_result

        # Run
        return run_process(
            [
                executable
            ],
            timeout=5
        )


# ==========================================
# MAIN LANGUAGE ROUTER
# ==========================================

def run_code(code: str, language: str):
    """Run the code once an account is free, or raise ServerBusy."""

    try:
        _current.user = _free_users.get(timeout=MAX_WAIT_SECONDS)
    except queue.Empty:
        raise ServerBusy() from None

    try:
        return run_language(code, language)

    finally:
        remove_leftover_files()
        _free_users.put(_current.user)


def run_language(code: str, language: str):

    language = language.lower().strip()

    if language == "python":

        return run_python_code(code)

    if language == "javascript":

        return run_javascript_code(code)

    if language == "typescript":

        return run_typescript_code(code)

    if language == "java":

        return run_java_code(code)

    if language == "c++":

        return run_cpp_code(code)

    return {
        "success": False,
        "output": "",
        "error": f"Unsupported language: {language}"
    }