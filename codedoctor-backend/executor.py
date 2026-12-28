import subprocess
import sys
import tempfile
import os
import shutil
import signal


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

# Restricted account created in the Dockerfile.
RUNNER_USER = "coderunner"


def running_as_root():
    return os.name != "nt" and os.geteuid() == 0


def allow_runner(path):
    """
    Give the restricted account access to a temporary
    file or folder. Only needed on the server.
    """

    if running_as_root():
        shutil.chown(path, RUNNER_USER, RUNNER_USER)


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

        account = pwd.getpwnam(RUNNER_USER)

        env["HOME"] = account.pw_dir

        options["user"] = account.pw_uid
        options["group"] = account.pw_gid
        options["extra_groups"] = []

    return options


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

        return f"Your program crashed ({name})."

    return f"Your program stopped with exit code {returncode}."


def stop_program(process, options):
    """
    Stop a program and everything it started.

    On the server, even root may not stop another user's
    programs, so a small helper does it as the restricted
    user. Never raises: the caller must always get a reply.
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

            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    "import os, sys; os.killpg(int(sys.argv[1]), 9)",
                    str(process.pid)
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                **options
            )

        else:

            os.killpg(process.pid, signal.SIGKILL)

    except ProcessLookupError:
        # Everything had already finished.
        pass

    except Exception as error:
        print("STOP PROGRAM ERROR:", repr(error))


def run_process(command, timeout=5):
    """
    Run a command in a separate process and capture
    its output and error.
    """

    try:
        options = isolation_options()

        process = subprocess.Popen(
            command,
            # There is no keyboard: a program that asks for input
            # should fail right away instead of waiting.
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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

    try:
        output, error_output = process.communicate(timeout=timeout)

    except subprocess.TimeoutExpired:

        return {
            "success": False,
            "output": "",
            "error": "Execution timed out. Your code took too long to finish."
        }

    except Exception as error:

        return {
            "success": False,
            "output": "",
            "error": str(error)
        }

    finally:
        # Also after a normal finish, in case the program
        # left something running in the background.
        stop_program(process, options)

        try:
            process.communicate(timeout=5)
        except Exception:
            pass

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