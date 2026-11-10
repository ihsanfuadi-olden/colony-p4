"""
This is a utility file for:
- sending local commands
- getting IP from UID
- sending remote commands

Original Author: Michael Kaca
Copyright @2026 Olden Labs
"""

import ipaddress
import logging
import math
import os
import socket
import subprocess
import threading
import time
from typing import Optional

import paramiko

_ssh_pool: dict = {}
_ssh_pool_lock = threading.Lock()


def _get_ssh(hostname, port, username, timeout):
    key = f"{username}@{hostname}:{port}"
    with _ssh_pool_lock:
        client = _ssh_pool.get(key)
        if client:
            transport = client.get_transport()
            if transport and transport.is_active():
                return client
            try:
                client.close()
            except Exception:
                pass
            del _ssh_pool[key]

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(hostname, port=port, username=username, timeout=timeout)
            _ssh_pool[key] = client
            return client
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            return None


def _remove_ssh(hostname, port, username):
    key = f"{username}@{hostname}:{port}"
    with _ssh_pool_lock:
        client = _ssh_pool.pop(key, None)
        if client:
            try:
                client.close()
            except Exception:
                pass


def close_all_ssh():
    with _ssh_pool_lock:
        for client in _ssh_pool.values():
            try:
                client.close()
            except Exception:
                pass
        _ssh_pool.clear()


def get_videos_dir() -> str:
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    config_path = os.path.join(script_dir, "server.conf")
    if os.path.exists(config_path):
        with open(config_path) as f:
            for line in f:
                if line.startswith("VIDEOS_DIR="):
                    val = line.strip().split("=", 1)[1]
                    return val.strip('"')
    return os.path.join(os.path.expanduser("~"), "dome_videos")


def ensure_videos_dirs(base_dir: str | None = None) -> str:
    if base_dir is None:
        base_dir = get_videos_dir()
    subdirs = ["raw", "concatenated", "used_raw_videos", "quarantine"]
    os.makedirs(base_dir, exist_ok=True)
    for sub in subdirs:
        os.makedirs(os.path.join(base_dir, sub), exist_ok=True)
    return base_dir


def smart_print(
    msg: str,
    verbose: bool = True,
    sp_logger: Optional[logging.Logger] = None,
    level: str = "info",
):
    """
    Smart way of printing - uses logger, levels, and even has a disable option

    Args:
        msg (str): the output msg
        verbose (bool, optional): If false and logger is None, does nothing. Defaults to True.
        sp_logger (logging, optional): the logging object. Defaults to None. If set to None, uses basic print instead
        level (str, optional): logging level - irrelevant if sp_logger==None. Defaults to "info".

    Raises:
        SystemError if incorrect level param has been given
    """
    if sp_logger is not None:
        if level == "info":
            sp_logger.info(msg)
        elif level in ["warn", "warning"]:
            sp_logger.warning(msg)
        elif level == "debug":
            sp_logger.debug(msg)
        elif level in ["error", "err"]:
            sp_logger.error(msg)
        elif level in ["critical", "crit"]:
            sp_logger.critical(msg)
        else:
            raise SystemError(
                f"Implementation error: logger level is invalid. Your input={level}"
            )
    elif verbose:
        print(msg)


def run_local_command(
    cmd, sudo=False, verbose=True, logger=None, exit_on_error=False, level="info"
):
    output = None
    error = None

    try:
        if sudo:
            cmd = "sudo bash -c '{}'".format(cmd)
        proc = subprocess.Popen(
            cmd,
            shell=True,
            stdin=None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            executable="/bin/bash",
        )
        smart_print(
            f"Local command = {cmd}", verbose=verbose, sp_logger=logger, level="debug"
        )
        output, error = proc.communicate(input=None)
        returncode = proc.returncode

        # Ensure we return a proper string instead of b'', use strip() to remove the extra newline
        output = output.decode("utf8").strip()
        error = error.decode("utf8").strip()

        if returncode != 0:
            raise SystemError(
                "Failed to execute local command: {}. Error = {}. Return code = {}".format(
                    cmd, error, returncode
                )
            )

    except Exception as e:
        smart_print(
            f"Caught unexpected error: {e}",
            verbose=verbose,
            sp_logger=logger,
            level="error",
        )
        if exit_on_error:
            smart_print(f"Exiting with error: {e}", sp_logger=logger, level="error")
            exit(1)

    return output, error


def run_remote_command(
    command,
    hostname,
    port,
    username,
    input=None,
    sudo=False,
    verbose=True,
    wait_time=1,
    connection_timeout=None,
    wait_until_done=False,
    logger=None,
):
    output = None
    success = False
    session = None

    ssh = _get_ssh(hostname, port, username, connection_timeout)
    if ssh is None:
        smart_print(
            f"Connection failed: could not connect to {hostname}",
            sp_logger=logger,
            level="error",
        )
        return False, None

    try:
        session = ssh.get_transport().open_session()
        session.set_combine_stderr(True)
        session.get_pty()

        if sudo:
            session.exec_command(f"sudo {command}")
        else:
            session.exec_command(f"{command}")

        if input is not None:
            session.send(input)
            session.shutdown_write()

        if verbose:
            smart_print(
                f"Running remote command: {command}", sp_logger=logger, level="info"
            )

        max_wait_time = connection_timeout if connection_timeout is not None else 10
        start_time = time.time()
        chunks = []
        while not session.exit_status_ready():
            if not wait_until_done and time.time() - start_time > max_wait_time:
                break
            if session.recv_ready():
                chunks.append(session.recv(4096).decode())
            else:
                time.sleep(0.1)
        while session.recv_ready():
            chunks.append(session.recv(4096).decode())
        output = "".join(chunks)

        if verbose:
            smart_print(
                f"Remote command output = {output}", sp_logger=logger, level="info"
            )

        if session.exit_status_ready():
            success = session.recv_exit_status() == 0

    except Exception as e:
        smart_print(
            f"Command failed on {hostname}: {e}", sp_logger=logger, level="error"
        )
        _remove_ssh(hostname, port, username)
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
    return success, output


def get_ip_from_uid(uid: str, logger: Optional[logging.Logger] = None) -> Optional[str]:
    """
    Get the IP address from the UID
    """
    uid = uid.strip()
    try:
        return resolve_hostname(uid, logger)
    except Exception as e:
        msg = f"Failed to get IP from UID: {uid}. Error = {e}"
        smart_print(msg, sp_logger=logger, level="error")
        return None


def resolve_hostname(
    uid: str, logger: Optional[logging.Logger] = None
) -> Optional[str]:
    """
    Resolve hostname using system resolver (mDNS via NSS if available)
    """

    # save old timeout, and restore it after usage
    # in case of edge case when other code need to use socket
    old_timeout = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(5)
        infos = socket.getaddrinfo(f"{uid}.local", None)
        for family, _, _, _, sockaddr in infos:
            ip = sockaddr[0]
            parsed = ipaddress.ip_address(ip)
            if parsed.version == 4:
                return ip
    except (socket.gaierror, socket.herror, socket.timeout):
        if uid:
            msg = f"Failed to resolve hostname for {uid}"
            smart_print(msg, sp_logger=logger, level="error")
    except OSError:
        pass
    finally:
        socket.setdefaulttimeout(old_timeout)
    return None


def get_uid_mappings(videos_dir: str) -> dict:
    """Try constants.py; on failure, rebuild from dome_videos/raw/ subdirs.

    setup_dome.sh can safely modify the file after a rebuild because the output
    preserves the same format (quoted keys/values, ``}`` on its own line).
    """
    try:
        from src.constants import UID_TO_HOSTNAME_MAPPINGS

        if isinstance(UID_TO_HOSTNAME_MAPPINGS, dict):
            return UID_TO_HOSTNAME_MAPPINGS
    except Exception:
        pass

    log = logging.getLogger(__name__)
    log.warning("constants.py corrupt or empty; rebuilding from %s/raw/", videos_dir)
    result = _rebuild_constants(videos_dir)

    # Clear stale cached module so the next call re-imports from the fixed file
    import sys

    sys.modules.pop("src.constants", None)
    return result


def _rebuild_constants(videos_dir: str) -> dict:
    """Scan raw/ directory to get device UID, then write to constants.py"""
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    constants_path = os.path.join(script_dir, "src", "constants.py")
    raw_dir = os.path.join(videos_dir, "raw")

    uids = set()
    if os.path.isdir(raw_dir):
        for d in os.listdir(raw_dir):
            uid_path = os.path.join(raw_dir, d)
            if os.path.isdir(uid_path) and os.listdir(uid_path):
                uids.add(d)

    lines = [
        "'''",
        "This file is generated by setup_dome.sh script",
        "'''",
        "",
        "UID_TO_HOSTNAME_MAPPINGS = {",
    ]
    for uid in sorted(uids):
        lines.append(f'    "{uid}": "{uid}",')
    lines.append("}")
    lines.append("")

    content = "\n".join(lines)
    tmp = constants_path + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(content)
        os.replace(tmp, constants_path)
    except OSError:
        pass

    return {uid: uid for uid in uids}


def get_disk_usage(path: str) -> tuple[float, float, float]:
    st = os.statvfs(path)

    block = st.f_frsize
    total_bytes = st.f_blocks * block
    free_bytes = st.f_bfree * block
    avail_bytes = st.f_bavail * block
    used_bytes = total_bytes - free_bytes

    total_gb = total_bytes / 1024**3
    used_gb = used_bytes / 1024**3

    pct = math.ceil(used_bytes / (used_bytes + avail_bytes) * 100)

    return used_gb, total_gb, pct
