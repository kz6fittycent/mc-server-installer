"""mc-server-installer background service.

Runs as a snap daemon (root, started by systemd at install and at boot) and
owns the Minecraft server: downloads it, starts it as the unprivileged
snap_daemon user, stops it cleanly, and answers requests from the menu over a
Unix socket - one JSON object per line, one reply per request. A request with
a "size" is followed by that many bytes of upload (a world, a jar).

Commands reach the server through its console (Java's stdin), which only this
service holds, and replies are read from its output. RCON stays off: vanilla
Minecraft binds RCON to the game's own address, so it cannot be kept to this
computer while the game is reachable by the family.

Bedrock players (phones, tablets, consoles) join through GeyserMC, with
Floodgate so they sign in with their own Microsoft account. Both are mods, so
with Bedrock on the server runs on Fabric: Fabric's launcher starts the same
vanilla server.jar with Fabric API, Geyser and Floodgate from Modrinth, built
for that Minecraft version (which limits Bedrock to versions they support).
They live in COMMON/bedrock, root's, outside the server folder: they are
downloads, not part of the world, and a restored backup belongs to snap_daemon.

The owner's own mods run on the same Fabric. Mods from Modrinth are chosen by
name and fetched like Geyser: the build for the server's Minecraft version,
with the mods they need, kept up to date daily and switched along with the
version. Jar files the owner brings themselves go in COMMON/mod-jars, as they
are: nothing can match those to a new Minecraft version.

Because systemd runs it, the server keeps going when the person who started
it logs out (which is what killed the 14.x server, started from a login). It
remembers whether the server should be running, so a snap refresh or a
reboot brings it back.

Only the server's owner - the person who runs this computer - may change it:
the first account to make a change becomes the owner, and root can hand it
over (`sudo mc-server-installer.ctl set-owner NAME`). Anyone else gets
status only.

Inside the snap, root has no CAP_DAC_OVERRIDE, CAP_FOWNER or CAP_KILL: it
cannot write into, chmod, or signal anything that belongs to snap_daemon. So
the server folder stays root's (group snap_daemon, 0775), the service only
ever replaces files whole, and whatever must act on snap_daemon's own files or
processes runs as snap_daemon (as_daemon).
"""

import asyncio
import collections
import glob
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

SNAP = os.environ["SNAP"]
COMMON = os.environ["SNAP_COMMON"]
SERVER_DIR = os.path.join(COMMON, "server")
BACKUP_DIR = os.path.join(COMMON, "backups")
INCOMING_DIR = os.path.join(COMMON, "incoming")
STATE_FILE = os.path.join(COMMON, "state.json")
PID_FILE = os.path.join(COMMON, "server.pid")
SOCKET_PATH = os.path.join(COMMON, "control.sock")
# current/ = Fabric's launcher + mods/ from Modrinth (Bedrock's and the owner's; named
# for its first use, and kept so for servers that already have it)
BEDROCK_DIR = os.path.join(COMMON, "bedrock")
MOD_JARS_DIR = os.path.join(COMMON, "mod-jars")  # jar files the owner added themselves

MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
PROFILE_URL = "https://api.mojang.com/users/profiles/minecraft/"
MODRINTH_API = "https://api.modrinth.com/v2"
MODRINTH_URL = MODRINTH_API + "/project/{}/version"
FABRIC_META = "https://meta.fabricmc.net/v2/versions"
XUID_URL = "https://api.geysermc.org/v2/xbox/xuid/"
USER_AGENT = "kz6fittycent/mc-server-installer (https://github.com/kz6fittycent/mc-server-installer)"
BEDROCK_MODS = ("fabric-api", "geyser", "floodgate")  # Modrinth projects
SEARCH_RESULTS = 8
# Ids in a fabric.mod.json "depends" that are not other mods to add.
NOT_MODS = {"minecraft", "fabricloader", "java", "fabric-api", "fabric"}
FABRIC_JAR = "fabric-server.jar"
BEDROCK_PORT = 19132      # Geyser's default; Bedrock's own default port
# Bedrock 26.60 (October 2026) drops RakNet for NetherNet (WebRTC), which
# Geyser does not turn on by itself. Both, for players on either side of it:
# RakNet on UDP 19132, NetherNet's signaling on TCP 19132 and its game traffic
# on UDP 19133. (Floodgate sign-in Geyser turns on by itself.)
GEYSER_OPTIONS = ("-DgeyserTransport=both", "-DgeyserWebrtcPort=19133")
STOP_GRACE = 120          # seconds to wait for the world to save on stop
CRASH_WINDOW = 600        # a second crash within this many seconds: give up
DEFAULT_RAM_MB = 2048
LOG_LINES = 1000          # console lines kept for the menu's console screen
BACKUPS_KEPT = 7          # of each automatic kind (daily, before-restore, before-update, before-mods)
DAY = 86400
HOUSEKEEPING_FIRST = 60   # seconds after the service starts
HOUSEKEEPING_EVERY = 3600
STARTUP_WAIT = 120        # seconds a command waits for the server to finish starting

# Requests anyone on the computer may make; everything else is the owner's.
READ_ONLY = {"status", "log", "get-properties", "list-backups", "players", "mods", "mod-pack"}

PLAYER_NAME = re.compile(r"^[A-Za-z0-9_]{3,16}$")
# Floodgate's name for a Bedrock player: a dot, then the gamertag with spaces as underscores.
BEDROCK_NAME = re.compile(r"^\.[A-Za-z0-9_]{1,15}$")
PROPERTY_KEY = re.compile(r"^[a-z0-9][a-z0-9.\-]*$")
JAR_NAME = re.compile(r"^[A-Za-z0-9._\-]{1,64}\.jar$")
VERSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\- ]{0,31}$")
MOD_SLUG = re.compile(r"^[A-Za-z0-9_.+!@$()'-]{1,64}$")  # Modrinth's project slugs and ids
BACKUP_NAME = re.compile(r"^backup-(manual|daily|before-restore|before-update|before-mods)-[0-9-]+\.tar\.gz$")
LOG_PREFIX = re.compile(r"^\[\d\d:\d\d:\d\d\] \[[^\]]+\](?: \([^)]*\))?:? ")
# Server-thread lines only: chat is printed as "<name> text", so a player
# cannot fake these by typing them. Fabric adds the logger's name:
# "[Server thread/INFO] (Minecraft) Done (...)".
SERVER_LINE = r"^\[\d\d:\d\d:\d\d\] \[Server thread/INFO\](?: \(Minecraft\))?:? "
JOINED = re.compile(SERVER_LINE + r"(\.?[A-Za-z0-9_]{1,16}) joined the game$")
DONE = re.compile(SERVER_LINE + r"Done \(")
LEFT = re.compile(SERVER_LINE + r"(\.?[A-Za-z0-9_]{1,16}) left the game$")
# Floodgate's id for a Bedrock player (from their Xbox id), logged before the whitelist
# turns them away - so a player the gamertag lookup does not know can be added after one try.
BEDROCK_SEEN = re.compile(r"^Floodgate player logged in as \.?([A-Za-z0-9_]{1,15}) joined "
                          r"\(UUID: (00000000-0000-0000-[0-9a-f]{4}-[0-9a-f]{12})\)")


def log(message):
    print(message, flush=True)  # stdout goes to the journal (snap logs)


class Refused(Exception):
    """A request we turn down with a plain explanation for the menu."""


def daemon_ids():
    entry = pwd.getpwnam("snap_daemon")
    return entry.pw_uid, entry.pw_gid


def user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def java_binary():
    found = sorted(glob.glob(os.path.join(SNAP, "usr/lib/jvm/java-*/bin/java")))
    if not found:
        raise RuntimeError("no Java found in the snap")
    return found[0]


def as_daemon(*command):
    """The argv prefix that runs a command as snap_daemon."""
    uid, gid = daemon_ids()
    return ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups",
            "--no-new-privs", "--", *command]


async def run_as_daemon(*command):
    helper = await asyncio.create_subprocess_exec(
        *as_daemon(*command), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": os.path.join(SNAP, "lib")})
    output, _ = await helper.communicate()
    return helper.returncode, output.decode(errors="replace")


class State:
    """What survives restarts: settings, owner, and whether the server should run."""

    def __init__(self):
        self.data = {"desired": "stopped", "ram_mb": DEFAULT_RAM_MB, "version": None,
                     "jar": "server.jar", "owner_uid": None, "migrated": False,
                     "autostart": True, "boot_id": None, "latest": None, "latest_checked": 0,
                     "previous_version": None, "pinned": False, "main_level": None,
                     "bedrock": False, "mods": {}, "bedrock_seen": {},
                     "geyser_moved_on": None, "own_mods": {}, "mod_jars": {},
                     "players_need": {}, "plan_revision": None}
        try:
            with open(STATE_FILE) as f:
                self.data.update(json.load(f))
        except FileNotFoundError:
            pass
        self.data.pop("rcon_password", None)  # from the phase 1 prototype
        self.save()

    def __getitem__(self, key):
        return self.data[key]

    def get(self, key, default=None):
        return self.data.get(key, default)

    def update(self, **changes):
        self.data.update(changes)
        self.save()

    def save(self):
        temp = STATE_FILE + ".tmp"
        with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self.data, f, indent=2)
        os.replace(temp, STATE_FILE)


class Server:
    def __init__(self, state):
        self.state = state
        self.process = None
        self.started_at = None
        self.stopping = False
        self.last_crash = None
        self.problem = None
        self.console_lock = asyncio.Lock()
        self.listeners = []
        self.lines = collections.deque(maxlen=LOG_LINES)  # (sequence number, text)
        self.line_seq = 0
        self.online = []  # players, from the server's join/leave lines
        self.ready = asyncio.Event()  # set when the server says "Done" after starting
        self.started_with = None  # the mods the running server started with (see mods_now)
        self.mods_lock = asyncio.Lock()

    @property
    def running(self):
        return self.process is not None and self.process.returncode is None

    # --- files ---------------------------------------------------------

    def properties(self):
        path = os.path.join(SERVER_DIR, "server.properties")
        values = {}
        try:
            with open(path) as f:
                for line in f:
                    if "=" in line and not line.startswith("#"):
                        key, value = line.rstrip("\n").split("=", 1)
                        values[key] = value
        except FileNotFoundError:
            pass
        return values

    def prepare_files(self):
        """server.properties with RCON off (see the module docstring)."""
        ensure_server_dir()
        props_path = os.path.join(SERVER_DIR, "server.properties")
        lines = []
        if os.path.exists(props_path):
            with open(props_path) as f:
                lines = f.read().splitlines()
        # Off even in a moved-over world that had it on: it would listen on
        # every network interface.
        if self.properties().get("enable-rcon") != "false":
            lines = [l for l in lines if not l.startswith("enable-rcon=")]
            lines.append("enable-rcon=false")
            write_file(props_path, "\n".join(lines) + "\n")

    # --- lifecycle -----------------------------------------------------

    async def start(self, ram_mb=None):
        if self.running:
            raise Refused("The server is already running.")
        if not await stop_leftover():
            raise Refused("An earlier copy of the server is still running and could not "
                          "be stopped. Restart the computer, then try again.")
        jar = self.state["jar"]
        if not os.path.exists(os.path.join(SERVER_DIR, jar)):
            raise Refused("Download the server first (option 1).")
        # Fabric's launcher runs server.jar itself; a custom jar runs as it is.
        launch = ["-jar", jar]
        if self.fabric_needed():
            current = os.path.join(BEDROCK_DIR, "current")
            if not os.path.exists(os.path.join(current, FABRIC_JAR)):
                await self.install_mods(await self.mod_plan(self.state["version"]))
            # Fabric takes a list of mod folders, separated like PATH.
            mods = [os.path.join(current, "mods")] + ([MOD_JARS_DIR] if self.state["mod_jars"] else [])
            launch = [*(GEYSER_OPTIONS if self.state.get("bedrock") else ()),
                      f"-Dfabric.addMods={os.pathsep.join(mods)}",
                      "-jar", os.path.join(current, FABRIC_JAR)]
        if not self.eula_accepted():
            raise Refused("Agree to the Minecraft EULA first (option 2).")
        ram_mb = int(ram_mb or self.state["ram_mb"])
        if ram_mb < 1024:
            raise Refused("The server needs at least 1024 MB (1 GB) of memory.")
        self.prepare_files()
        console_path = os.path.join(SERVER_DIR, "console.log")
        if os.path.exists(console_path) and os.stat(console_path).st_uid != 0:
            os.replace(console_path, console_path + ".old")
        self.process = await asyncio.create_subprocess_exec(
            *as_daemon(java_binary(), "-Xms128M", f"-Xmx{ram_mb}M", "-XX:+UseG1GC",
                       *launch, "nogui"),
            cwd=SERVER_DIR, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={"PATH": os.environ.get("PATH", ""), "HOME": SERVER_DIR, "LANG": "C.UTF-8"})
        asyncio.create_task(self.pump(self.process, console_path))
        self.started_at = time.time()
        self.online = []
        self.ready = asyncio.Event()
        self.stopping = False
        self.problem = None
        self.started_with = self.mods_now()
        self.state.update(desired="running", ram_mb=ram_mb)
        with open(PID_FILE, "w") as f:
            f.write(str(self.process.pid))
        log(f"server started: pid {self.process.pid}, {ram_mb} MB, {os.path.basename(launch[-1])}")
        asyncio.create_task(self.watch(self.process))
        return {"ok": True, "pid": self.process.pid}

    async def pump(self, process, console_path):
        """Copy the server's output to console.log, the console screen, and
        anyone waiting for a reply. Always draining it also keeps Java from
        blocking on a full pipe."""
        with open(console_path, "ab") as console:
            while line := await process.stdout.readline():
                console.write(line)
                console.flush()
                text = line.decode(errors="replace").rstrip()
                self.line_seq += 1
                self.lines.append((self.line_seq, text))
                if not self.ready.is_set() and DONE.match(text):
                    self.ready.set()
                if match := JOINED.match(text):
                    self.online.append(match.group(1))
                elif (match := LEFT.match(text)) and match.group(1) in self.online:
                    self.online.remove(match.group(1))
                elif match := BEDROCK_SEEN.match(LOG_PREFIX.sub("", text)):
                    self.saw_bedrock_player("." + match.group(1), match.group(2))
                for queue in list(self.listeners):
                    queue.put_nowait(text)

    def saw_bedrock_player(self, name, uuid):
        seen = dict(self.state.get("bedrock_seen") or {})
        if seen.get(name.lower()) != uuid:
            seen[name.lower()] = uuid
            self.state.update(bedrock_seen=seen)

    async def console_command(self, text, first_wait=3.0, settle=0.4, until=None):
        """Type a command into the server console; return the lines it printed.

        Replies are not marked as such, so this collects what the server
        prints until it goes quiet for `settle` seconds - or, with `until`,
        until a line contains that text.
        """
        if "\n" in text or "\r" in text:
            raise Refused("A command must be a single line.")
        # Typed while the server is still starting, a command's "reply" would be
        # whatever start-up line comes next - so wait until it is ready.
        deadline = time.monotonic() + STARTUP_WAIT
        while not self.ready.is_set():
            if not self.running:  # it stopped (or crashed) while starting
                raise Refused("The server is not running.")
            if time.monotonic() > deadline:
                raise Refused("The server is still starting. Try again in a minute.")
            await asyncio.sleep(0.5)
        if not self.running:
            raise Refused("The server is not running.")
        async with self.console_lock:
            queue = asyncio.Queue()
            self.listeners.append(queue)
            try:
                self.process.stdin.write(text.encode() + b"\n")
                await self.process.stdin.drain()
                lines = []
                timeout = first_wait
                while True:
                    try:
                        line = await asyncio.wait_for(queue.get(), timeout)
                    except asyncio.TimeoutError:
                        break
                    lines.append(LOG_PREFIX.sub("", line))
                    if until and until in line:
                        break
                    timeout = first_wait if until else settle
                return lines
            finally:
                self.listeners.remove(queue)

    async def watch(self, process):
        code = await process.wait()
        if self.stopping or process is not self.process:
            return
        log(f"server exited by itself with code {code}")
        now = time.time()
        if self.last_crash and now - self.last_crash < CRASH_WINDOW:
            self.problem = (f"The server stopped twice within {CRASH_WINDOW // 60} minutes "
                            f"(exit code {code}). Its last lines are in the console screen.")
            log("second crash in the window - not restarting")
            return
        self.last_crash = now
        log("restarting it once")
        try:
            await self.start()
        except Refused as error:
            self.problem = str(error)

    async def stop(self, remember=True):
        """Stop cleanly: 'stop' on the console, wait for the save, force only as a last resort.

        remember=False is for the service itself shutting down (snap refresh,
        reboot): the server should come back afterwards.
        """
        if remember:
            self.state.update(desired="stopped")
        if not self.running:
            return {"ok": True, "note": "The server was not running."}
        self.stopping = True
        process = self.process
        # Minecraft can occasionally turn a "stop" down ("An unexpected error
        # occurred while trying to execute that command", seen once when it
        # arrived the instant start-up finished). So: watch for it to take,
        # type it once more, then SIGTERM (which also saves), and only kill
        # as a last resort.
        how = await self.ask_to_stop(process)
        try:
            await asyncio.wait_for(process.wait(), STOP_GRACE)
        except asyncio.TimeoutError:
            log(f"server did not stop within {STOP_GRACE}s - killing it")
            await signal_server(process.pid, "KILL")
            await process.wait()
            how += "+kill"
        log(f"server stopped ({how})")
        return {"ok": True, "how": how}

    async def ask_to_stop(self, process):
        """Get the server to begin shutting down; return how it was asked."""
        queue = asyncio.Queue()
        self.listeners.append(queue)
        try:
            for attempt in ("console", "console-again"):
                try:
                    process.stdin.write(b"stop\n")
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    break
                deadline = time.monotonic() + 10
                while (left := deadline - time.monotonic()) > 0:
                    try:
                        line = await asyncio.wait_for(queue.get(), left)
                    except asyncio.TimeoutError:
                        break
                    if "Stopping server" in line or "Stopping the server" in line:
                        return attempt
                if process.returncode is not None:
                    return attempt
                log(f"'stop' did not take ({attempt})")
        finally:
            self.listeners.remove(queue)
        log("sending SIGTERM (Minecraft saves the world on it)")
        await signal_server(process.pid, "TERM")
        return "sigterm"

    def eula_accepted(self):
        try:
            with open(os.path.join(SERVER_DIR, "eula.txt")) as f:
                return "eula=true" in f.read()
        except FileNotFoundError:
            return False

    # --- requests ------------------------------------------------------

    def status(self, caller):
        owner = self.state["owner_uid"]
        props = self.properties()
        reply = {"ok": True, "running": self.running, "desired": self.state["desired"],
                 "version": self.state["version"], "jar": self.state["jar"],
                 "ram_mb": self.state["ram_mb"], "eula": self.eula_accepted(),
                 "downloaded": os.path.exists(os.path.join(SERVER_DIR, self.state["jar"])),
                 "migrated": self.state["migrated"], "problem": self.problem,
                 "owner": user_name(owner) if owner is not None else None,
                 "you": user_name(caller),
                 "you_may_change": caller == 0 or owner is None or caller == owner,
                 "address": lan_address(), "port": int(props.get("server-port") or 25565),
                 "motd": props.get("motd"), "white_list_on": props.get("white-list") == "true",
                 "autostart": self.state["autostart"], "update_available": self.update_available(),
                 "previous_version": self.state["previous_version"],
                 "pinned": self.state.get("pinned", False), "latest": self.state["latest"],
                 "level": props.get("level-name") or "world",
                 "bedrock": bool(self.state.get("bedrock")), "bedrock_port": BEDROCK_PORT,
                 "bedrock_connect": bool(self.state.get("bedrock")) and not mounts_readable(),
                 "bedrock_restart": self.restart_waiting() == "geyser",
                 "mods_restart": self.restart_waiting() == "mods",
                 "mod_count": len(self.state["own_mods"]) + len(self.state["mod_jars"]),
                 "geyser_moved_on": self.geyser_moved_on(),
                 "can_roll_back": os.path.exists(os.path.join(SERVER_DIR, "server.jar.previous"))}
        backups = self.backups()
        reply["last_backup"] = backups[0]["time"] if backups else None
        if self.running:
            reply["pid"] = self.process.pid
            reply["uptime_s"] = int(time.time() - self.started_at)
            reply["ready"] = self.ready.is_set()
            reply["players"] = list(self.online)
            reply["players_max"] = int(props.get("max-players") or 20)
        return reply

    def console_log(self, since):
        if self.lines:
            return {"ok": True, "lines": [t for s, t in self.lines if s > since],
                    "seq": self.lines[-1][0]}
        try:  # not running since the service started: show the last run's end
            with open(os.path.join(SERVER_DIR, "console.log"), errors="replace") as f:
                tail = collections.deque(f, maxlen=200)
            return {"ok": True, "lines": [l.rstrip("\n") for l in tail], "seq": 0}
        except FileNotFoundError:
            return {"ok": True, "lines": [], "seq": 0}

    async def download(self, version=None, world=None):
        """The latest server, or a chosen version (option 18).

        A chosen version that is not the latest is "pinned": no update alerts
        for it until the latest is downloaded again. Switching to a chosen
        version backs the world up first and restarts a running server, since
        the point is to switch now (players' games must match it).
        """
        wanted = None if version in (None, "") else str(version).strip()
        if wanted is not None and not VERSION_NAME.match(wanted):
            raise Refused("Type a version like 26.2.")
        if world not in (None, "keep", "new"):
            raise Refused("Choose a new world or your current one.")
        version, url, sha1 = await asyncio.to_thread(server_download, wanted)
        latest = version if wanted is None else (await asyncio.to_thread(server_download))[0]
        # Before anything changes: Bedrock players and the mods must still work afterwards.
        plan = await self.mod_plan(version)
        switching = ((wanted is not None and (version != self.state["version"]
                                              or self.state["jar"] != "server.jar"))
                     or (wanted is None and bool(self.state.get("main_level"))))
        restart = False
        if switching:
            if self.has_world():
                await self.backup("before-update")
            restart = self.running
            if restart:
                await self.stop()
        ensure_server_dir()
        try:
            await asyncio.to_thread(fetch_verified, url, sha1, os.path.join(SERVER_DIR, "server.jar"))
            if plan:
                await self.install_mods(plan)
        except Exception:
            if restart:  # leave the family's server as it was, not stopped
                await self.start()
            raise
        pinned = version != latest
        jars_note = self.jars_note(version) if version != self.state["version"] else None
        self.state.update(version=version, jar="server.jar", latest=latest,
                          latest_checked=time.time(), pinned=pinned)
        world_note = self.switch_world(version, world if wanted is not None else None,
                                       back_to_latest=wanted is None)
        log(f"downloaded server {version}" + (" (chosen; pinned)" if pinned else ""))
        asyncio.create_task(self.check_geyser())
        if restart:
            await self.start()
            note = "The server is restarting with it."
        else:
            note = "It is used the next time the server starts." if self.running else None
        note = " ".join(n for n in (world_note, note, jars_note) if n) or None
        return {"ok": True, "version": version, "note": note, "pinned": pinned}

    def switch_world(self, version, world, back_to_latest):
        """level-name for option 18's "new world", and back again with the latest.

        A new world for an older version lives in its own folder, so the
        current one (played on a newer version) is set aside untouched;
        going back to the latest version switches back to it.
        """
        current = self.level_name()
        if world == "new":
            main = self.state.get("main_level") or current
            level = "world-" + re.sub(r"[^A-Za-z0-9._-]", "-", version)
            self.set_properties({"level-name": level})
            self.state.update(main_level=main)
            return f"New world \"{level}\"; your world \"{main}\" is kept for later."
        if back_to_latest and self.state.get("main_level") and current != self.state["main_level"]:
            main = self.state["main_level"]
            self.set_properties({"level-name": main})
            self.state.update(main_level=None)
            return f"Back to your world \"{main}\"; the \"{current}\" world is kept too."
        return None

    async def command(self, text):
        if not self.running:
            raise Refused("The server is not running.")
        return {"ok": True, "reply": await self.console_command(text.strip())}

    async def player(self, action, name):
        """Whitelist, op or deop a player - live when running, in the files when not.

        A Bedrock player is ".Gamertag", as Floodgate names them in the game.
        Minecraft's own commands look names up with Mojang, which does not know
        them, so their whitelist entries are written to the file (and reloaded).
        """
        name = (name or "").strip()
        bedrock = name.startswith(".")
        if bedrock:
            name = name.replace(" ", "_")
            if not BEDROCK_NAME.match(name):
                raise Refused("A Bedrock player is a dot and their gamertag, like .Steve "
                              "(up to 15 letters, digits or spaces).")
            if action in ("whitelist", "op") and not self.state.get("bedrock"):
                raise Refused("Turn on Bedrock players in Settings first.")
        elif not PLAYER_NAME.match(name):
            raise Refused("A Minecraft name is 3 to 16 letters, digits or underscores.")
        command = {"whitelist": "whitelist add", "unwhitelist": "whitelist remove",
                   "op": "op", "deop": "deop"}[action]
        if self.running and not (bedrock and action in ("whitelist", "unwhitelist")):
            reply = await self.console_command(f"{command} {name}")
            if bedrock and any("does not exist" in line for line in reply):
                raise Refused(f"{name} must be playing on the server to become an operator "
                              "while it runs.")
            return {"ok": True, "reply": reply}
        reply = await self.edit_player_file(action, name, bedrock)
        if self.running:
            await self.console_command("whitelist reload")
            reply = [line.removesuffix(" (applies when the server starts)") for line in reply]
        return {"ok": True, "reply": reply}

    async def edit_player_file(self, action, name, bedrock):
        filename = "ops.json" if action in ("op", "deop") else "whitelist.json"
        path = os.path.join(SERVER_DIR, filename)
        entries = await read_server_json(filename)
        entries = [e for e in entries if e.get("name", "").lower() != name.lower()]
        if action in ("deop", "unwhitelist"):
            write_file(path, json.dumps(entries, indent=2) + "\n")
            done = "is no longer an operator" if action == "deop" else "is off the whitelist"
            return [f"{name} {done}"]
        if bedrock:
            profile = await asyncio.to_thread(lookup_bedrock_player, name,
                                              self.state.get("bedrock_seen") or {})
            if profile is None:
                raise Refused(f"The Xbox gamertag {name[1:]} wasn't found. If the spelling is "
                              "right, have them try to join this server once (they will be "
                              "turned away), then add them again.")
        else:
            profile = await asyncio.to_thread(lookup_player, name)
        if profile is None:
            raise Refused(f"There is no Minecraft account called {name}.")
        entry = {"uuid": profile["uuid"], "name": profile["name"]}
        if action == "op":
            entry.update(level=4, bypassesPlayerLimit=False)
        entries.append(entry)
        write_file(path, json.dumps(entries, indent=2) + "\n")
        done = "added to the whitelist" if action == "whitelist" else "made an operator"
        return [f"{profile['name']} {done} (applies when the server starts)"]

    async def players(self):
        props = self.properties()
        return {"ok": True,
                "whitelist": sorted(e["name"] for e in await read_server_json("whitelist.json")),
                "ops": sorted(e["name"] for e in await read_server_json("ops.json")),
                "online": list(self.online) if self.running else [],
                "white_list_on": props.get("white-list") == "true"}

    def set_properties(self, values):
        """Set some server.properties values, keeping every other line."""
        ensure_server_dir()
        path = os.path.join(SERVER_DIR, "server.properties")
        lines = []
        if os.path.exists(path):
            with open(path) as f:
                lines = f.read().splitlines()
        for key, value in values.items():
            lines = [l for l in lines if not l.startswith(key + "=")]
            lines.append(f"{key}={value}")
        write_file(path, "\n".join(lines) + "\n")

    async def settings(self, fields):
        """The Settings screen and the first-run walkthrough: name, whitelist, memory,
        autostart, Bedrock players."""
        props = {}
        restart = False
        if "motd" in fields:
            motd = str(fields["motd"]).strip()
            if not motd or len(motd) > 59 or any(c in motd for c in "\r\n\\"):
                raise Refused("The server name is 1 to 59 characters on one line.")
            props["motd"] = motd
        if "white_list" in fields:
            on = "true" if fields["white_list"] else "false"
            if self.running and self.properties().get("white-list") != on:
                # Live, so nobody has to wait for a restart for it to count.
                await self.console_command("whitelist " + ("on" if fields["white_list"] else "off"))
            props.update({"white-list": on, "enforce-whitelist": on})
        if "bedrock" in fields and bool(fields["bedrock"]) != bool(self.state.get("bedrock")):
            if fields["bedrock"]:
                if self.state["jar"] != "server.jar" or not self.state["version"]:
                    raise Refused("Bedrock players need the standard Minecraft server: "
                                  "download it first (option 1).")
            # Off as well: Geyser must not stay among the owner's own mods.
            await self.install_mods(await self.mod_plan(self.state["version"],
                                                         bedrock=bool(fields["bedrock"])))
            self.state.update(bedrock=bool(fields["bedrock"]))
            log("Bedrock players " + ("on" if fields["bedrock"] else "off"))
            asyncio.create_task(self.check_geyser())
            restart = self.running
        if "ram_mb" in fields:
            ram_mb = int(fields["ram_mb"])
            if ram_mb < 1024:
                raise Refused("The server needs at least 1024 MB (1 GB) of memory.")
            restart = restart or ram_mb != self.state["ram_mb"]
            self.state.update(ram_mb=ram_mb)
        if "autostart" in fields:
            self.state.update(autostart=bool(fields["autostart"]))
        current = self.properties()
        changed = {k for k, v in props.items() if current.get(k) != v} - {"white-list", "enforce-whitelist"}
        if props:
            self.set_properties(props)
        note = ("Restart the server to use the new settings."
                if self.running and (changed or restart) else None)
        return {"ok": True, "note": note}

    async def replace_world(self, archive, keep_jars):
        """Swap the server's files for an archive's (a moved-over world, a backup).

        The current files are kept beside it in COMMON, never deleted. With
        keep_jars the server jars come along (backups leave them out).
        """
        kept = None
        if os.path.isdir(SERVER_DIR) and os.listdir(SERVER_DIR):
            kept = os.path.join(COMMON, time.strftime("previous-%Y-%m-%d-%H%M%S"))
            # Renaming the folder itself only needs COMMON, which is root's;
            # the snap_daemon-owned contents come along untouched.
            os.rename(SERVER_DIR, kept)
        ensure_server_dir()
        if kept and keep_jars:
            for jar in os.listdir(kept):
                if jar.endswith(".jar") or jar == "server.jar.previous":
                    shutil.copy(os.path.join(kept, jar), os.path.join(SERVER_DIR, jar))
        code, output = await run_as_daemon("/usr/bin/python3", "-m", "mcsi.extract",
                                           archive, SERVER_DIR)
        if code != 0:
            raise Refused(f"The files could not be unpacked: {output.strip()[-300:]}")
        return kept, output.strip()

    async def restore(self, name):
        if not BACKUP_NAME.match(name or ""):
            raise Refused("There is no backup by that name.")
        archive = os.path.join(BACKUP_DIR, name)
        if not os.path.exists(archive):
            raise Refused("There is no backup by that name.")
        was_running = self.running
        safety = await self.backup("before-restore") if self.has_world() else None
        await self.stop()
        kept, _ = await self.replace_world(archive, keep_jars=True)
        log(f"restored {name}")
        if kept and safety:
            await remove_folder(kept)  # the safety backup holds the same files
        if was_running:
            await self.start()
        return {"ok": True, "safety_backup": safety and safety["name"]}

    async def check_for_update(self):
        try:
            version, _, _ = await asyncio.to_thread(latest_server)
        except Exception as error:  # offline: try again at the next check
            log(f"update check failed: {error}")
            return
        self.state.update(latest=version, latest_checked=time.time())

    def update_available(self):
        latest, current = self.state["latest"], self.state["version"]
        if (self.state["jar"] != "server.jar" or self.state.get("pinned")
                or not latest or latest == current):
            return None
        return latest

    async def update(self):
        """Back up, stop, get the new server (keeping the old one), start again."""
        await self.check_for_update()
        latest = self.update_available()
        if not latest:
            raise Refused("You already have the latest Minecraft server.")
        await self.mod_plan(latest)  # refuses if Bedrock or a mod can't follow yet
        was_running = self.running
        old_version = self.state["version"]
        if self.has_world():
            await self.backup("before-update")
        await self.stop()
        jar = os.path.join(SERVER_DIR, "server.jar")
        if os.path.exists(jar):
            os.replace(jar, jar + ".previous")
        try:
            result = await self.download()
        except Exception:
            if os.path.exists(jar + ".previous"):
                os.replace(jar + ".previous", jar)
            if was_running:
                await self.start()
            raise
        self.state.update(previous_version=old_version)
        if was_running:
            await self.start()
        return {"ok": True, "version": result["version"], "note": result["note"]}

    async def rollback(self):
        """Go back to the server jar the last update replaced."""
        jar = os.path.join(SERVER_DIR, "server.jar")
        if not os.path.exists(jar + ".previous"):
            raise Refused("There is no previous Minecraft version to go back to.")
        if self.mods_wanted() and not self.state["previous_version"]:
            raise Refused("The previous version is unknown, so Bedrock support and your mods "
                          "can't follow. Turn Bedrock players off and remove your mods first.")
        plan = await self.mod_plan(self.state["previous_version"])
        was_running = self.running
        await self.stop()
        if plan:
            await self.install_mods(plan)
        os.replace(jar, jar + ".swap")
        os.replace(jar + ".previous", jar)
        os.replace(jar + ".swap", jar + ".previous")
        self.state.update(version=self.state["previous_version"],
                          previous_version=self.state["version"], jar="server.jar")
        if was_running:
            await self.start()
        return {"ok": True, "version": self.state["version"]}

    def level_name(self):
        return self.properties().get("level-name") or "world"

    def has_current_world(self):
        return os.path.isfile(os.path.join(SERVER_DIR, self.level_name(), "level.dat"))

    async def version_check(self, version):
        """Before option 18 switches: does that version exist, and would it be older than the world?"""
        version = str(version or "").strip()
        if not VERSION_NAME.match(version):
            raise Refused("Type a version like 26.2.")
        version = (await asyncio.to_thread(server_download, version))[0]  # refuses unknown ones
        world = self.has_current_world()
        older = False
        if world:
            chosen, played = await asyncio.to_thread(release_times, version, self.state["version"])
            # A world from an unknown version (moved over from 14.x) counts as possibly newer.
            older = played is None or (chosen is not None and chosen < played)
        return {"ok": True, "version": version, "has_world": world, "older_than_world": older,
                "world_version": self.state["version"], "level": self.level_name()}

    def has_world(self):
        return any(os.path.isfile(os.path.join(SERVER_DIR, d, "level.dat"))
                   for d in os.listdir(SERVER_DIR)) if os.path.isdir(SERVER_DIR) else False

    def backups(self):
        ensure_backup_dir()
        found = []
        for name in os.listdir(BACKUP_DIR):
            match = BACKUP_NAME.match(name)
            if match:
                path = os.path.join(BACKUP_DIR, name)
                found.append({"name": name, "kind": match.group(1), "path": path,
                              "size": os.path.getsize(path), "time": os.path.getmtime(path)})
        return sorted(found, key=lambda b: b["time"], reverse=True)  # newest first

    def rotate(self, kind):
        """Keep the newest BACKUPS_KEPT of an automatic kind; manual ones are never deleted."""
        if kind == "manual":
            return
        for old in [b for b in self.backups() if b["kind"] == kind][BACKUPS_KEPT:]:
            os.unlink(old["path"])  # BACKUP_DIR is root's, so root may remove it
            log(f"removed old backup {old['name']}")

    async def housekeeping(self):
        """Once an hour: a daily backup while the server runs, and a daily update check."""
        await asyncio.sleep(HOUSEKEEPING_FIRST)
        await self.check_geyser()
        while True:
            try:
                await self.players_need_after_update()
                if time.time() - self.state["latest_checked"] > DAY:
                    await self.check_for_update()
                    await self.refresh_mods()
                daily = [b for b in self.backups() if b["kind"] == "daily"]
                due = not daily or time.time() - daily[0]["time"] > DAY
                if self.running and due and time.time() - self.started_at > 30:
                    await self.backup("daily")
            except Exception as error:  # never let housekeeping take the service down
                log(f"housekeeping: {error!r}")
            await asyncio.sleep(HOUSEKEEPING_EVERY)

    async def players_need_after_update(self):
        """What players need, worked out again the first time a new revision of this snap
        runs: it may judge that differently, and the Mods list shouldn't wait for the daily
        refresh to say so. Tried again next hour if Modrinth can't be reached."""
        revision = os.environ.get("SNAP_REVISION")
        if revision == self.state.get("plan_revision"):
            return
        if self.fabric_needed():
            try:
                plan = await self.mod_plan(self.state["version"])
            except Exception as error:
                log(f"could not check what players need: {error}")
                return
            self.state.update(players_need=plan["players_need"])
        self.state.update(plan_revision=revision)

    async def refresh_mods(self):
        """Newer builds of the mods for the same Minecraft: Geyser's follow Bedrock's own
        updates, which players' phones and tablets install by themselves, and the owner's
        mods get their fixes."""
        if not self.fabric_needed():
            return
        await self.check_geyser()
        try:
            plan = await self.mod_plan(self.state["version"])
        except Exception as error:  # offline, or a mod lost its build: the daily backup still runs
            log(f"mod refresh failed: {error}")
            return
        if not plan:
            return
        if {p: f for p, (f, _, _) in plan["mods"].items()} == self.state.get("mods"):
            # The same files, but what players need may have changed (or not been known yet).
            if plan["players_need"] != self.state.get("players_need"):
                self.state.update(players_need=plan["players_need"])
            return
        await self.install_mods(plan)
        log(f"mods updated: {', '.join(self.state['mods'].values())}")
        if self.running and not self.online:  # nobody to disconnect: use it now
            log("restarting the server (nobody is playing) to use it")
            await self.stop(remember=False)
            await self.start()

    async def check_geyser(self):
        """Has Geyser moved on from this server's Minecraft? Daily, and as soon as it
        could have changed: when the service starts, Bedrock is turned on, or the
        version switches - not a day later."""
        if not self.state.get("bedrock") or self.state["jar"] != "server.jar":
            return
        version = self.state["version"]
        try:
            newer = await asyncio.to_thread(geyser_moved_on, version)
        except Exception as error:  # offline: the next check tries again
            log(f"Geyser check failed: {error}")
            return
        self.state.update(geyser_moved_on={"version": version, "to": newer} if newer else None)

    def restart_waiting(self):
        """The running server started with other mods than a start now would use:
        "geyser" for only newer builds of Bedrock's, "mods" for any other change."""
        if not self.running or self.started_with is None:
            return None
        (mods_then, jars_then), (mods, jars) = self.started_with, self.mods_now()
        if jars_then != jars or mods_then.keys() != mods.keys():
            return "mods"
        newer = {p for p in mods if mods[p] != mods_then[p]}
        if not newer:
            return None
        return "geyser" if self.state.get("bedrock") and newer <= set(BEDROCK_MODS) else "mods"

    # --- mods (Fabric) -------------------------------------------------

    def mods_wanted(self, bedrock=None, own=None, jars=None):
        """Whether anything needs Fabric: Bedrock players or the owner's mods."""
        bedrock = self.state.get("bedrock") if bedrock is None else bedrock
        own = self.state["own_mods"] if own is None else own
        jars = self.state["mod_jars"] if jars is None else jars
        return bool(bedrock or own or jars)

    def fabric_needed(self):
        """Whether the server starts on Fabric (a custom server jar runs as it is)."""
        return self.state["jar"] == "server.jar" and self.mods_wanted()

    def mods_now(self):
        """What a start would load: ({project: file}, jar files)."""
        if not self.fabric_needed():
            return {}, ()
        return dict(self.state["mods"]), tuple(sorted(self.state["mod_jars"]))

    async def mod_plan(self, version, bedrock=None, own=None, jars=None):
        """The Modrinth mods and Fabric launcher for a Minecraft version, from the
        settings (or the changed ones given); None when nothing needs Fabric."""
        bedrock = self.state.get("bedrock") if bedrock is None else bedrock
        own = self.state["own_mods"] if own is None else own
        jars = self.state["mod_jars"] if jars is None else jars
        if not self.mods_wanted(bedrock, own, jars):
            return None
        if not version:
            raise Refused("Press 1 to download the Minecraft server first: Bedrock support and "
                          "mods are fetched for its version.")
        # Fabric API is the one thing the owner's jar files commonly need that we can know of.
        extra = ["fabric-api"] if any(j.get("fabric_api") for j in jars.values()) else []
        return await asyncio.to_thread(fabric_plan, version, bool(bedrock),
                                       {**own, **{p: {"title": p} for p in extra if p not in own}})

    async def install_mods(self, plan):
        async with self.mods_lock:
            self.state.update(mods=await asyncio.to_thread(install_fabric, plan) if plan else {},
                              players_need=plan.get("players_need", {}) if plan else {})

    def need_standard(self):
        if self.state["jar"] != "server.jar" or not self.state["version"]:
            raise Refused("Mods need the standard Minecraft server: download it first (option 1).")

    def restart_note(self):
        return "It counts once the server restarts: stop it (13) and start it again." if self.running else None

    def jars_note(self, version):
        if not self.state["mod_jars"]:
            return None
        return (f"Your mods from Modrinth were switched to Minecraft {version}; check that your "
                "own jar files work with it too.")

    def mod_info(self, project, info, file):
        """One of the owner's mods: players need it too when a mod it needs is one they need."""
        need = (self.state.get("players_need") or {}).get(project, [])
        return {"project": project, **info, "file": file, "players_need": need,
                "client": "required" if need else info["client"]}

    def players_note(self, project, title):
        need = (self.state.get("players_need") or {}).get(project)
        if not need:
            return None
        return (f"Players need {', '.join(need)} in their own Minecraft too, with Fabric: {title} "
                "needs it, and they can't join without it.")

    def mods_info(self):
        own, installed = self.state["own_mods"], self.state["mods"]
        bedrock = set(BEDROCK_MODS) if self.state.get("bedrock") else set()
        return {"ok": True, "version": self.state["version"],
                "standard": self.state["jar"] == "server.jar" and bool(self.state["version"]),
                "bedrock": bool(self.state.get("bedrock")),
                "mods": [self.mod_info(p, info, installed.get(p))
                         for p, info in sorted(own.items(), key=lambda i: i[1]["title"].lower())],
                "jars": [{"file": f, **info} for f, info in sorted(self.state["mod_jars"].items())],
                "also": sorted(p for p in installed if p not in own and p not in bedrock)}

    async def players_pack(self):
        """A Modrinth modpack (modrinth.index.json) of the mods players need to join, for the
        menu to save as a .mrpack: the builds this server has, downloaded from Modrinth."""
        self.need_standard()
        if not self.fabric_needed() or not (self.state["own_mods"] or self.state["mod_jars"]):
            raise Refused("Players don't need any mods to join this server, so there is nothing "
                          "to share.")
        version = self.state["version"]
        name = re.sub(r"(§|\\u00[aA]7).", "", self.properties().get("motd") or "").strip()
        try:
            async with self.mods_lock:  # an update swaps the mods folder
                pack = await asyncio.to_thread(players_pack, version, name or "Minecraft server",
                                               self.state["own_mods"], self.state["mod_jars"],
                                               self.state["mods"])
        except (urllib.error.URLError, TimeoutError):
            raise Refused("Couldn't reach Modrinth to look up the mods. Check the internet "
                          "connection and try again.")
        note = None
        if self.restart_waiting() == "mods":
            note = ("This pack has your latest mod changes, which the server hasn't started with "
                    "yet: stop it (13) and start it again.")
        return {"ok": True, **pack, "note": note}

    async def search_mods(self, query):
        self.need_standard()
        query = str(query or "").strip()
        if not query or len(query) > 80 or "\n" in query:
            raise Refused("Type a few words to look for, like \"minimap\" or \"backpacks\".")
        hits = await asyncio.to_thread(modrinth_search, query, self.state["version"])
        for hit in hits:
            hit["added"] = hit["project"] in self.state["own_mods"]
        return {"ok": True, "version": self.state["version"], "hits": hits}

    async def change_mods(self, plan):
        """The owner's mods change: back up the world first, since removing a mod takes its
        blocks and items out of the world (and a new one may change it) at the next start."""
        if self.has_world():
            await self.backup("before-mods")
        await self.install_mods(plan)

    async def add_mod(self, project):
        """A mod from Modrinth, with the mods it needs, built for this server's Minecraft."""
        self.need_standard()
        project = str(project or "").strip()
        if not MOD_SLUG.match(project):
            raise Refused("Choose a mod from the search.")
        info = await asyncio.to_thread(modrinth_project, project)
        title, slug = info["title"], info["slug"]
        if info.get("project_type") != "mod":
            raise Refused(f"{title} is not a mod (it is a {info.get('project_type')}).")
        if "fabric" not in (info.get("loaders") or []):
            raise Refused(f"{title} has no Fabric version, and this server runs Fabric mods.")
        if info.get("server_side") == "unsupported":
            raise Refused(f"{title} only runs on players' own computers, not on a server: each "
                          "player adds it to their Minecraft.")
        if slug in ("geyser", "floodgate"):
            raise Refused("Turn on Bedrock players in Settings instead (press s).")
        if slug in self.state["own_mods"]:
            raise Refused(f"{title} is already added.")
        own = {**self.state["own_mods"],
               slug: {"title": title, "client": info.get("client_side") or "unknown"}}
        await self.change_mods(await self.mod_plan(self.state["version"], own=own))
        self.state.update(own_mods=own)
        log(f"mod added: {slug} ({self.state['mods'].get(slug)})")
        note = " ".join(n for n in (self.players_note(slug, title), self.restart_note()) if n)
        return {"ok": True, "title": title, "client": self.mod_info(slug, own[slug], None)["client"],
                "note": note or None}

    async def put_mod_jar(self, upload, name):
        """A Fabric mod's jar file, as the owner brings it."""
        self.need_standard()
        if not JAR_NAME.match(name or ""):
            raise Refused("A jar name is letters, digits, dots, dashes or underscores, ending in .jar.")
        if not upload:
            raise Refused("The jar file did not come along.")
        info = await asyncio.to_thread(inspect_mod_jar, upload)
        jars = {**self.state["mod_jars"], name: info}
        await self.change_mods(await self.mod_plan(self.state["version"], jars=jars))
        os.makedirs(MOD_JARS_DIR, mode=0o755, exist_ok=True)
        os.chmod(upload, 0o644)
        os.replace(upload, os.path.join(MOD_JARS_DIR, name))
        self.state.update(mod_jars=jars)
        log(f"mod jar added: {name} ({info['name']})")
        note = self.restart_note()
        if info["needs"]:
            note = " ".join(n for n in (f"It needs these mods too: {', '.join(info['needs'])}. "
                                        "Add them if they aren't yet.", note) if n)
        return {"ok": True, "name": info["name"], "note": note}

    async def remove_mod(self, project=None, jar=None):
        own, jars = dict(self.state["own_mods"]), dict(self.state["mod_jars"])
        if project:
            if own.pop(project, None) is None:
                raise Refused("That mod is not added.")
        elif jar:
            if jars.pop(jar, None) is None:
                raise Refused("That jar file is not added.")
        else:
            raise Refused("Choose a mod to remove.")
        await self.change_mods(await self.mod_plan(self.state["version"], own=own, jars=jars))
        self.state.update(own_mods=own, mod_jars=jars)
        if jar:
            try:
                os.unlink(os.path.join(MOD_JARS_DIR, jar))  # a name from the state, not the request
            except FileNotFoundError:
                pass
        log(f"mod removed: {project or jar}")
        return {"ok": True, "note": self.restart_note()}

    def geyser_moved_on(self):
        """The newer Minecraft Geyser is now made for, if it no longer makes builds for ours."""
        moved = self.state.get("geyser_moved_on")
        if (not moved or not self.state.get("bedrock") or self.state["jar"] != "server.jar"
                or moved["version"] != self.state["version"]):
            return None  # checked for another version: a switch since then answers it
        return moved["to"]

    def get_properties(self):
        try:
            with open(os.path.join(SERVER_DIR, "server.properties")) as f:
                return {"ok": True, "text": f.read()}
        except FileNotFoundError:
            return {"ok": True, "text": "", "note": "The server creates this file the first "
                    "time it starts. Start it once, then come back."}

    def put_properties(self, text):
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key = stripped.split("=", 1)[0]
            if "=" not in stripped or not PROPERTY_KEY.match(key):
                raise Refused(f"Line {number} is not a setting (setting=value): {line[:40]}")
        ensure_server_dir()
        write_file(os.path.join(SERVER_DIR, "server.properties"), text.rstrip("\n") + "\n")
        self.prepare_files()  # RCON stays off whatever was typed
        note = "Restart the server to use the new settings." if self.running else None
        return {"ok": True, "note": note}

    async def backup(self, kind="manual"):
        """A consistent copy of the world and settings, saved while the server runs."""
        ensure_backup_dir()
        if not os.path.isdir(SERVER_DIR) or not os.listdir(SERVER_DIR):
            raise Refused("There is nothing to back up yet.")
        name = time.strftime(f"backup-{kind}-%Y-%m-%d-%H%M%S.tar.gz")
        path = os.path.join(BACKUP_DIR, name)
        if self.running:
            await self.console_command("save-off")
            await self.console_command("save-all flush", first_wait=60, until="Saved the game")
        try:
            code, output = await run_as_daemon("/usr/bin/python3", "-m", "mcsi.pack",
                                               SERVER_DIR, path)
        finally:
            if self.running:
                await self.console_command("save-on")
        if code != 0:
            if os.path.exists(path + ".part"):
                os.unlink(path + ".part")  # BACKUP_DIR is root's, so root may remove it
            raise Refused(f"The backup could not be written: {output.strip()[-300:]}")
        log(f"backup written: {name}")
        self.rotate(kind)
        return {"ok": True, "path": path, "name": name, "size": os.path.getsize(path)}

    async def import_world(self, upload):
        """Replace the server's files with a moved-over 14.x world (a tar.gz)."""
        if self.running:
            raise Refused("Stop the server before moving a world over.")
        kept, output = await self.replace_world(upload, keep_jars=False)
        self.state.update(migrated=True, version=None, jar="server.jar", desired="stopped")
        if kept:
            log(f"world moved over; the previous files are in {kept}")
        return {"ok": True, "kept": kept, "note": output or None}

    def put_jar(self, upload, name):
        if not JAR_NAME.match(name or ""):
            raise Refused("A jar name is letters, digits, dots, dashes or underscores, ending in .jar.")
        jar = "custom-" + name
        ensure_server_dir()
        target = os.path.join(SERVER_DIR, jar)
        if os.path.lexists(target):
            os.unlink(target)
        os.chmod(upload, 0o644)
        os.replace(upload, target)
        self.state.update(jar=jar)
        return {"ok": True, "jar": jar}


async def read_server_json(name):
    """A JSON file from the server folder ([] if missing or unreadable).

    Minecraft writes some files readable by snap_daemon only; root inside the
    snap cannot read past that, so fall back to reading it as snap_daemon.
    """
    path = os.path.join(SERVER_DIR, name)
    try:
        with open(path) as f:
            text = f.read()
    except FileNotFoundError:
        return []
    except PermissionError:
        code, text = await run_as_daemon("/usr/bin/cat", path)
        if code != 0:
            return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return data if isinstance(data, list) else []


async def remove_folder(path):
    """Delete a set-aside server folder (COMMON/previous-*).

    Its contents are mostly snap_daemon's, which root cannot delete here, so
    snap_daemon empties it (the folder itself is root's and group-writable),
    then root removes the empty folder from COMMON.
    """
    if not os.path.basename(path).startswith("previous-") or os.path.dirname(path) != COMMON:
        raise ValueError(f"not a set-aside server folder: {path}")
    code, output = await run_as_daemon("/usr/bin/find", path, "-mindepth", "1", "-delete")
    try:
        os.rmdir(path)
    except OSError as error:
        log(f"could not remove {path}: {error} {output.strip()[-200:]}")


def current_boot_id():
    with open("/proc/sys/kernel/random/boot_id") as f:
        return f.read().strip()


async def signal_server(pid, name):
    """Send a signal to the server as snap_daemon (root lacks CAP_KILL here)."""
    code, _ = await run_as_daemon("/usr/bin/kill", "-s", name, str(pid))
    return code == 0


def ensure_server_dir():
    _, gid = daemon_ids()
    os.makedirs(SERVER_DIR, exist_ok=True)
    os.chown(SERVER_DIR, 0, gid)
    os.chmod(SERVER_DIR, 0o775)  # no setgid: the snap sandbox refuses it


def ensure_backup_dir():
    """Backups are written by snap_daemon (see mcsi.pack), into a folder root keeps."""
    _, gid = daemon_ids()
    os.makedirs(BACKUP_DIR, exist_ok=True)
    os.chown(BACKUP_DIR, 0, gid)
    os.chmod(BACKUP_DIR, 0o775)


def write_file(path, text, mode=0o664):
    """Replace a file whole, owned by snap_daemon so Java can rewrite it too."""
    uid, gid = daemon_ids()
    temp = path + ".tmp"
    if os.path.lexists(temp):  # a leftover may already be snap_daemon's
        os.unlink(temp)
    with open(temp, "w") as f:
        f.write(text)
    # Mode first: once the file is snap_daemon's, root can no longer change it.
    os.chmod(temp, mode)
    os.chown(temp, uid, gid)
    os.replace(temp, path)


def lan_address():
    """This computer's address on the home network (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
    except OSError:
        return None


def manifest():
    with urllib.request.urlopen(MANIFEST_URL, timeout=20) as r:
        return json.load(r)


def release_times(*versions):
    """When each version came out (ISO time strings, which sort by date); None if unknown."""
    by_id = {v["id"]: v["releaseTime"] for v in manifest()["versions"]}
    return [by_id.get(v) for v in versions]


def server_download(wanted=None):
    """(version, url, sha1) of a server jar from Mojang's list: the latest release, or `wanted`."""
    manifest_data = manifest()
    version = wanted or manifest_data["latest"]["release"]
    entry = next((v for v in manifest_data["versions"] if v["id"] == version), None)
    if entry is None:
        raise Refused(f"There is no Minecraft version called {version}. "
                      f"Versions look like {manifest_data['latest']['release']}.")
    with urllib.request.urlopen(entry["url"], timeout=20) as r:
        details = json.load(r)
    server = details.get("downloads", {}).get("server")
    if not server:
        raise Refused(f"Mojang has no server download for Minecraft {version}.")
    return version, server["url"], server["sha1"]


def latest_server():
    return server_download()


def fetch_verified(url, sha1, target):
    """Download to a temporary file; only a jar matching Mojang's SHA-1 replaces the old one."""
    partial = target + ".part"
    digest = hashlib.sha1()
    with urllib.request.urlopen(url, timeout=60) as r, open(partial, "wb") as f:
        for chunk in iter(lambda: r.read(1 << 16), b""):
            digest.update(chunk)
            f.write(chunk)
    if digest.hexdigest() != sha1:
        os.unlink(partial)
        raise Refused("The download was damaged (checksum mismatch). Nothing was changed.")
    os.chmod(partial, 0o644)
    os.replace(partial, target)


def mounts_readable():
    """Whether the mount-observe plug is connected. Without it Java cannot tell
    which filesystem holds a file, and Geyser's NetherNet - the only way newer
    Bedrock versions connect - does not start (the older RakNet still does)."""
    try:
        with open("/proc/self/mounts") as f:
            f.read(1)
        return True
    except OSError:
        return False


def http_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as r:
        return json.load(r)


def modrinth_project(project):
    """A Modrinth project's details, by slug or id."""
    try:
        return http_json(f"{MODRINTH_API}/project/{urllib.parse.quote(project)}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise Refused(f"There is no mod called {project} on Modrinth.")
        raise


def modrinth_search(query, version):
    """Fabric mods on Modrinth that run on a server and have a build for `version`."""
    facets = [["project_type:mod"], ["categories:fabric"], [f"versions:{version}"],
              ["server_side:required", "server_side:optional"]]
    found = http_json(f"{MODRINTH_API}/search?" + urllib.parse.urlencode(
        {"query": query, "facets": json.dumps(facets), "limit": SEARCH_RESULTS}))
    return [{"project": h["slug"], "title": h["title"], "description": h.get("description") or "",
             "client": h.get("client_side") or "unknown", "downloads": h.get("downloads", 0)}
            for h in found.get("hits", [])]


def newest_build(project, version):
    """A Modrinth project's newest Fabric build for a Minecraft version, or None."""
    query = urllib.parse.urlencode({"loaders": '["fabric"]', "game_versions": json.dumps([version])})
    builds = sorted(http_json(f"{MODRINTH_URL.format(urllib.parse.quote(project))}?{query}"),
                    key=lambda b: b["date_published"], reverse=True)
    return builds[0] if builds else None


def stable_fabric_loader(version):
    """Fabric's newest stable loader for a Minecraft version, or None."""
    quoted = urllib.parse.quote(version)
    return next((l["loader"]["version"] for l in http_json(f"{FABRIC_META}/loader/{quoted}")
                 if l["loader"]["stable"]), None)


def fabric_plan(version, bedrock, own):
    """What the server needs on Fabric for a Minecraft version: the newest builds of
    Bedrock's mods (Fabric API, Geyser, Floodgate) if `bedrock`, of the owner's mods
    (`own`, {slug: {"title": ...}}) and of every mod those need, and Fabric's launcher.
    "players_need" says, for each of the owner's mods, which mods it needs that players
    must have too: a mod can run on the server only while a library it needs adds items.

    Refuses when one of them has no build for that version (yet).
    """
    mods, seen = {}, set()
    needs, players_must = {}, {}  # slug -> slugs it needs; slug -> title, when players need it
    queue = [(p, None) for p in (BEDROCK_MODS if bedrock else ())] + [(p, "own") for p in own]
    while queue:
        project, wanted_by = queue.pop(0)
        try:
            build = newest_build(project, version)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            # The author took it off Modrinth: no build will ever come.
            if wanted_by == "own":
                raise Refused(f"{own[project]['title']} is no longer on Modrinth (its author "
                              "removed it), so it can't follow Minecraft. Remove it in Mods "
                              "(press o).")
            raise Refused(f"{wanted_by or 'Bedrock support'} needs {project}, which is no "
                          "longer on Modrinth.")
        if build is None:
            if wanted_by is None:
                raise Refused(f"Bedrock players can't join Minecraft {version} yet: {project} has no "
                              "version for it. New Minecraft versions usually get one within days.")
            if wanted_by == "own":
                raise Refused(f"{own[project]['title']} has no version for Minecraft {version} yet. "
                              "Remove it in Mods (press o), or wait: mods usually catch up "
                              "within days or weeks.")
            raise Refused(f"{wanted_by} needs {project}, which has no version for Minecraft "
                          f"{version} yet.")
        if build["project_id"] in seen:
            continue
        seen.add(build["project_id"])
        file = next((f for f in build["files"] if f["primary"]), build["files"][0])
        mods[project] = (file["filename"], file["url"], file["hashes"]["sha1"])
        for need in build.get("dependencies") or []:
            if need.get("dependency_type") != "required":
                continue
            need_id = need.get("project_id") or \
                http_json(f"{MODRINTH_API}/version/{need['version_id']}")["project_id"]
            # By slug, so the same mod has one name however it was asked for.
            info = modrinth_project(need_id)
            needs.setdefault(project, []).append(info["slug"])
            if info.get("client_side") == "required":
                players_must[info["slug"]] = info["title"]
            if need_id not in seen:
                queue.append((info["slug"], own.get(project, {}).get("title") or project))
    quoted = urllib.parse.quote(version)
    loader = stable_fabric_loader(version)
    installer = next((i["version"] for i in http_json(f"{FABRIC_META}/installer") if i["stable"]), None)
    if not loader or not installer:
        raise Refused(f"Mods can't run on Minecraft {version}: Fabric does not support it.")
    players_need = {}
    for root in own:
        found, stack = set(), list(needs.get(root, []))
        while stack:  # everything the mod needs, and what those need
            dep = stack.pop()
            if dep not in found and dep != root:
                found.add(dep)
                stack.extend(needs.get(dep, []))
        titles = sorted(players_must[d] for d in found if d in players_must)
        if titles:
            players_need[root] = titles
    return {"version": version, "mods": mods, "players_need": players_need,
            "launcher": f"{FABRIC_META}/loader/{quoted}/{loader}/{installer}/server/jar"}


def players_pack(version, name, own, jars, installed):
    """What players need to join, as a Modrinth modpack's index: the mods they must have, and
    what those need, in the builds this server has. Modrinth says which build each file is by
    its checksum. Starts from the owner's mods, so Bedrock's (server only) stay out.

    "jars" and "check" are what the pack can't settle: the owner's own jar files, which aren't
    on Modrinth, and mods Modrinth doesn't say players need or not.
    """
    builds, starts, also, check = {}, set(), set(), []
    jars_for_players = [j for j in jars.values() if j.get("client") != "unsupported"]
    for project, filename in installed.items():
        with open(os.path.join(BEDROCK_DIR, "current", "mods", filename), "rb") as f:
            sha1 = hashlib.file_digest(f, "sha1").hexdigest()
        try:
            build = http_json(f"{MODRINTH_API}/version_file/{sha1}?algorithm=sha1")
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            check.append(filename)  # gone from Modrinth since it was installed
            continue
        file = next(f for f in build["files"] if f["hashes"].get("sha1") == sha1)
        builds[build["project_id"]] = (build, file, modrinth_project(build["project_id"]))
        if project in own:
            starts.add(build["project_id"])
        if project == "fabric-api" and any(j.get("fabric_api") for j in jars_for_players):
            also.add(build["project_id"])  # those jars won't load without it

    def with_needs(projects, leave_out=()):
        found, stack = set(), list(projects)
        while stack:
            project = stack.pop()
            if project in found or project not in builds \
                    or builds[project][2].get("client_side") in leave_out:
                continue
            found.add(project)
            for need in builds[project][0].get("dependencies") or []:
                if need.get("dependency_type") == "required":
                    stack.append(need.get("project_id") or http_json(
                        f"{MODRINTH_API}/version/{need['version_id']}")["project_id"])
        return found

    reached = with_needs(starts)
    must = {p for p in reached if builds[p][2].get("client_side") == "required"}
    wanted = with_needs(must | also, leave_out=("unsupported",))
    check += sorted(builds[p][2]["title"] for p in reached - wanted
                    if builds[p][2].get("client_side") not in ("optional", "unsupported", "required"))
    jar_names = sorted(j["name"] for j in jars_for_players)
    if not wanted:
        unsettled = jar_names + check
        raise Refused("There is nothing from Modrinth to put in a pack. " + (
            f"Check whether players need these, and send them yourself: {', '.join(unsettled)}."
            if unsettled else "Players don't need any of these mods to join."))
    loader = stable_fabric_loader(version)
    if not loader:
        raise Refused(f"Fabric does not support Minecraft {version}.")
    files = [{"path": f"mods/{file['filename']}",
              "hashes": {"sha1": file["hashes"]["sha1"], "sha512": file["hashes"]["sha512"]},
              "env": {"client": "required", "server": "required"},
              "downloads": [file["url"]], "fileSize": file["size"]}
             for _, file, _ in (builds[p] for p in wanted)]
    index = {"formatVersion": 1, "game": "minecraft", "name": name,
             "versionId": time.strftime("%Y-%m-%d"),
             "summary": f"The mods players need to join {name}.",
             "files": sorted(files, key=lambda f: f["path"]),
             "dependencies": {"minecraft": version, "fabric-loader": loader}}
    return {"index": index, "mods": sorted(builds[p][2]["title"] for p in wanted),
            "jars": jar_names, "check": check}


def inspect_mod_jar(path):
    """What a jar file the owner brings says about itself; refuses what is not a server-side
    Fabric mod, saying what it is instead where that can be told."""
    try:
        with zipfile.ZipFile(path) as jar:
            names = set(jar.namelist())
            if "fabric.mod.json" not in names:
                if names & {"META-INF/mods.toml", "META-INF/neoforge.mods.toml"}:
                    raise Refused("That is a Forge or NeoForge mod, and this server runs Fabric mods. "
                                  "Look for the Fabric version of it.")
                if "quilt.mod.json" in names:
                    raise Refused("That is a Quilt mod, and this server runs Fabric mods. "
                                  "Look for the Fabric version of it.")
                if names & {"plugin.yml", "paper-plugin.yml"}:
                    raise Refused("That is a plugin for Paper or Spigot servers, not a Fabric mod.")
                raise Refused("That jar is not a Fabric mod (it has no fabric.mod.json).")
            if jar.getinfo("fabric.mod.json").file_size > 1 << 20:
                raise Refused("That mod's fabric.mod.json is too big to be real.")
            data = json.loads(jar.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
    except (zipfile.BadZipFile, OSError):
        raise Refused("That file is not a jar (a mod is a .jar file).")
    except (RuntimeError, NotImplementedError):  # encrypted, or packed in a way zipfile can't read
        raise Refused("That jar can't be opened here.")
    except ValueError:
        raise Refused("That mod's fabric.mod.json can't be read.")
    if not isinstance(data, dict):
        raise Refused("That mod's fabric.mod.json can't be read.")
    name = str(data.get("name") or data.get("id") or "the mod")[:64]
    environment = data.get("environment", "*")
    if environment == "client":
        raise Refused(f"{name} only runs on players' own computers, not on a server: each player "
                      "adds it to their Minecraft.")
    depends = data.get("depends") if isinstance(data.get("depends"), dict) else {}
    return {"name": name, "fabric_api": bool({"fabric-api", "fabric"} & set(depends)),
            "client": "unsupported" if environment == "server" else "unknown",
            "needs": sorted(str(d)[:64] for d in depends if d not in NOT_MODS)[:10]}


def geyser_moved_on(version):
    """The Minecraft version the newest Geyser is built for, if that is newer than `version`
    and leaves it out. Geyser for Fabric is only built for the newest Minecraft, so a server
    kept on an older one stops getting Bedrock's updates, and Geyser says it is out of date."""
    query = urllib.parse.urlencode({"loaders": '["fabric"]'})
    builds = sorted(http_json(f"{MODRINTH_URL.format('geyser')}?{query}"),
                    key=lambda b: b["date_published"], reverse=True)
    if not builds or version in builds[0]["game_versions"]:
        return None
    newest = builds[0]["game_versions"][-1]
    ours, theirs = release_times(version, newest)
    # Newer only: a new Minecraft can come out before Geyser has a build for it.
    return newest if ours and theirs and theirs > ours else None


def install_fabric(plan):
    """Put a plan's launcher and mods in BEDROCK_DIR/current, all at once.

    They are gathered in next/ first (files that did not change are copied,
    not downloaded again), so a failed download leaves current/ as it was.
    Returns {project: file name}.
    """
    current, ready = os.path.join(BEDROCK_DIR, "current"), os.path.join(BEDROCK_DIR, "next")
    shutil.rmtree(ready, ignore_errors=True)
    os.makedirs(os.path.join(ready, "mods"), mode=0o755)
    for project, (filename, url, sha1) in plan["mods"].items():
        target = os.path.join(ready, "mods", filename)
        have = os.path.join(current, "mods", filename)
        if os.path.exists(have):
            shutil.copy(have, target)
        else:
            fetch_verified(url, sha1, target)
    # Fabric publishes no checksum for the launcher; it comes over HTTPS.
    request = urllib.request.Request(plan["launcher"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as r, \
            open(os.path.join(ready, FABRIC_JAR), "wb") as f:
        shutil.copyfileobj(r, f)
    os.chmod(os.path.join(ready, FABRIC_JAR), 0o644)
    old = os.path.join(BEDROCK_DIR, "old")
    shutil.rmtree(old, ignore_errors=True)
    if os.path.exists(current):
        os.rename(current, old)
    os.rename(ready, current)
    shutil.rmtree(old, ignore_errors=True)
    return {project: filename for project, (filename, _, _) in plan["mods"].items()}


def lookup_bedrock_player(name, seen):
    """Floodgate's id for a Bedrock player (".Gamertag"), or None if unknown.

    GeyserMC's lookup only knows gamertags that have played on some Geyser
    server; `seen` holds the ones that tried to join this one.
    """
    if name.lower() in seen:
        return {"uuid": seen[name.lower()], "name": name}
    gamertag = name[1:].replace("_", " ")  # Floodgate turned its spaces into underscores
    try:
        data = http_json(XUID_URL + urllib.parse.quote(gamertag))
    except urllib.error.HTTPError as error:
        if error.code in (400, 404, 503):  # 503: "Unable to find user in our cache"
            return None
        raise
    if not data.get("xuid"):
        return None
    raw = f"{int(data['xuid']):016x}"
    return {"uuid": f"00000000-0000-0000-{raw[:4]}-{raw[4:]}", "name": name}


def lookup_player(name):
    """Mojang's id for a player name, or None if there is no such account."""
    try:
        with urllib.request.urlopen(PROFILE_URL + urllib.parse.quote(name), timeout=15) as r:
            if r.status != 200:
                return None
            data = json.load(r)
    except urllib.error.HTTPError as error:
        if error.code in (204, 404):
            return None
        raise
    raw = data["id"]
    uuid = f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"
    return {"uuid": uuid, "name": data["name"]}


async def stop_leftover():
    """Stop a server a previous run of the service left behind.

    With stop-mode: sigterm, systemd signals only the service. If the service
    itself ever dies (a bug, or systemd's stop timeout), Java keeps running,
    and a fresh service must not start a second one on the same port.
    Returns True when no leftover server is running any more.
    """
    try:
        with open(PID_FILE) as f:
            pid = int(f.read())
        # Root may not read another user's /proc/<pid>/cmdline here, but it
        # may stat the directory: a live process owned by snap_daemon with
        # the pid we recorded is our server.
        if os.stat(f"/proc/{pid}").st_uid != daemon_ids()[0]:
            return True
    except (FileNotFoundError, ValueError):
        return True
    # Its console belonged to the service that died, so SIGTERM it: Minecraft
    # saves the world on SIGTERM (a marker block survived this in phase 1).
    log(f"found a server left running (pid {pid}) - stopping it (SIGTERM saves the world)")
    if not await signal_server(pid, "TERM"):
        log("could not signal it")
        return False
    for _ in range(STOP_GRACE):
        if not os.path.exists(f"/proc/{pid}"):
            log("leftover server stopped")
            return True
        await asyncio.sleep(1)
    log("leftover server did not stop - killing it")
    await signal_server(pid, "KILL")
    await asyncio.sleep(2)
    return not os.path.exists(f"/proc/{pid}")


def peer_uid(writer):
    sock = writer.get_extra_info("socket")
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


async def receive_upload(reader, size):
    """Read `size` bytes after the request line into a file in INCOMING_DIR."""
    os.makedirs(INCOMING_DIR, mode=0o755, exist_ok=True)
    path = os.path.join(INCOMING_DIR, f"upload-{time.time_ns()}")
    remaining = size
    with open(path, "wb") as f:
        while remaining:
            chunk = await reader.read(min(remaining, 1 << 20))
            if not chunk:
                os.unlink(path)
                raise Refused("The upload was cut off.")
            f.write(chunk)
            remaining -= len(chunk)
    os.chmod(path, 0o644)  # snap_daemon unpacks worlds from here
    return path


async def main():
    ensure_server_dir()
    state = State()
    server = Server(state)
    boot_id = current_boot_id()
    booted = state["boot_id"] is not None and state["boot_id"] != boot_id
    state.update(boot_id=boot_id)

    async def handle(reader, writer):
        upload = None
        try:
            request = json.loads(await reader.readline())
            name = request.get("cmd")
            caller = peer_uid(writer)
            if name not in READ_ONLY:
                owner = state["owner_uid"]
                if owner is None and caller != 0:
                    state.update(owner_uid=caller)
                    log(f"{user_name(caller)} is now the server's owner")
                elif caller not in (0, owner):
                    raise Refused(f"Only {user_name(owner)} can change this server.")
                log(f"request {name!r} from {user_name(caller)}")
            if request.get("size"):
                upload = await receive_upload(reader, int(request["size"]))

            if name == "status":
                reply = server.status(caller)
            elif name == "log":
                reply = server.console_log(int(request.get("since", 0)))
            elif name == "download":
                reply = await server.download(request.get("version"), request.get("world"))
            elif name == "version-check":
                reply = await server.version_check(request.get("version"))
            elif name == "accept-eula":
                ensure_server_dir()
                write_file(os.path.join(SERVER_DIR, "eula.txt"),
                           "# Accepted in mc-server-installer (https://aka.ms/MinecraftEULA)\neula=true\n")
                reply = {"ok": True}
            elif name == "start":
                reply = await server.start(request.get("ram_mb"))
            elif name == "stop":
                reply = await server.stop()
            elif name == "command":
                reply = await server.command(request["text"])
            elif name in ("whitelist", "unwhitelist", "op", "deop"):
                reply = await server.player(name, request.get("name"))
            elif name == "players":
                reply = await server.players()
            elif name == "settings":
                reply = await server.settings({k: v for k, v in request.items()
                                               if k in ("motd", "white_list", "ram_mb", "autostart",
                                                        "bedrock")})
            elif name == "restore":
                reply = await server.restore(request.get("name"))
            elif name == "update":
                reply = await server.update()
            elif name == "rollback":
                reply = await server.rollback()
            elif name == "get-properties":
                reply = server.get_properties()
            elif name == "put-properties":
                reply = server.put_properties(request["text"])
            elif name == "backup":
                reply = await server.backup()
            elif name == "list-backups":
                reply = {"ok": True, "backups": server.backups()}
            elif name == "import-world":
                reply = await server.import_world(upload)
            elif name == "put-jar":
                reply = server.put_jar(upload, request.get("name"))
                upload = None  # moved into place
            elif name == "use-jar":
                if not os.path.exists(os.path.join(SERVER_DIR, request.get("jar", ""))):
                    raise Refused("That jar is not on the server.")
                state.update(jar=request["jar"])
                reply = {"ok": True}
            elif name == "mods":
                reply = server.mods_info()
            elif name == "mod-pack":
                reply = await server.players_pack()
            elif name == "mod-search":
                reply = await server.search_mods(request.get("query"))
            elif name == "mod-add":
                reply = await server.add_mod(request.get("project"))
            elif name == "mod-put-jar":
                reply = await server.put_mod_jar(upload, request.get("name"))
                upload = None  # moved into place
            elif name == "mod-remove":
                reply = await server.remove_mod(request.get("project"), request.get("jar"))
            elif name == "set-owner":
                if caller != 0:
                    raise Refused("Changing the owner takes sudo.")
                state.update(owner_uid=pwd.getpwnam(request["user"]).pw_uid)
                reply = {"ok": True, "owner": request["user"]}
            else:
                raise Refused(f"Unknown request {name!r}.")
        except Refused as error:
            log(f"request {name!r} refused: {error}")
            reply = {"ok": False, "error": str(error)}
        except Exception as error:
            log(f"request failed: {error!r}")
            reply = {"ok": False, "error": f"Something went wrong: {error}"}
        finally:
            if upload and os.path.exists(upload):
                os.unlink(upload)
        try:
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
            writer.close()
        except (ConnectionResetError, BrokenPipeError):
            pass  # the menu went away before the answer; the request still ran

    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    listener = await asyncio.start_unix_server(handle, SOCKET_PATH, limit=1 << 20)
    os.chmod(SOCKET_PATH, 0o666)  # every local user may ask; only the owner may change
    log(f"listening on {SOCKET_PATH}")

    try:
        clear = await stop_leftover()
    except Exception as error:  # never let this crash-loop the service
        log(f"could not check for a leftover server: {error}")
        clear = False
    if not clear:
        server.problem = ("An earlier copy of the server is still running and could not be "
                          "stopped. Restart the computer, then open the menu again.")
        log("not starting a second server")
    elif state["desired"] == "running":
        # A new boot id means the computer restarted (rather than a snap
        # refresh or a service restart, which always bring the server back).
        if booted and not state["autostart"]:
            log("the computer restarted and 'start with the computer' is off - leaving it stopped")
            state.update(desired="stopped")
        else:
            log("the server was running before - starting it again")
            try:
                await server.start()
            except Refused as error:
                server.problem = str(error)
                log(f"could not start it: {error}")
    asyncio.create_task(server.housekeeping())

    finished = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, finished.set)
    await finished.wait()

    log("service stopping (refresh, reboot or snap stop) - saving the world first")
    listener.close()
    await server.stop(remember=False)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
