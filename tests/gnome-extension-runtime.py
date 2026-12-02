import configparser
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile

shell, mutter, gjs, script, gsconnect, *sources = map(Path, sys.argv[1:])
wrapper = (shell / "bin/gnome-shell").read_bytes().decode(errors="ignore")
paths = re.findall(r"--prefix 'GI_TYPELIB_PATH' ':' '([^']+)'", wrapper)
assert paths, "GNOME Shell wrapper must declare its pinned typelib dependencies"
major = shell.name.rsplit("-", 1)[1].split(".")[0]
env = dict(os.environ)
env["GI_TYPELIB_PATH"] = ":".join([
    str(shell / "lib/gnome-shell"), str(mutter / f"lib/mutter-{major}"), *paths,
])
env["LD_LIBRARY_PATH"] = ":".join([
    str(shell / "lib/gnome-shell"), str(mutter / f"lib/mutter-{major}"),
])
result = subprocess.run([str(gjs), "-m", str(script), major, *map(str, sources)], env=env)
if result.returncode:
    raise SystemExit(result.returncode)

extension = gsconnect / "share/gnome-shell/extensions/gsconnect@andyholmes.github.io"
for path in [extension, Path(os.environ["XDG_DATA_HOME"]) / "gnome-shell/extensions" / extension.name]:
    with tempfile.NamedTemporaryFile(mode="w", suffix=".js", dir=os.environ["XDG_RUNTIME_DIR"]) as module:
        module.write(f"""
const {{setup, setupGettext}} = await import({json.dumps((extension / "utils/setup.js").as_uri())});
setup({json.dumps(str(path))});
setupGettext();
if (_('Share') !== 'Teilen')
    throw new Error('German Share translation missing for ' + {json.dumps(str(path))});
""")
        module.flush()
        translation = subprocess.run([str(gjs), "-m", module.name], capture_output=True, text=True,
                                     env=dict(os.environ, LANGUAGE="de", LC_ALL="de_DE.UTF-8"), timeout=20)
    assert translation.returncode == 0, (translation.returncode, translation.stdout, translation.stderr)
    print(f"PASS GSConnect installed gettext: German translation from {path}", flush=True)

daemon = extension / "service/daemon.js"
help_result = subprocess.run([str(daemon), "--help"], capture_output=True, text=True, timeout=20)
assert help_result.returncode == 0, (help_result.returncode, help_result.stdout, help_result.stderr)
assert "--list-devices" in help_result.stdout, help_result.stdout
print("PASS GSConnect direct daemon launch: installed interpreter and runtime imports", flush=True)

service = configparser.ConfigParser(interpolation=None)
service.read(gsconnect / "share/dbus-1/services/org.gnome.Shell.Extensions.GSConnect.service")
assert service["D-BUS Service"]["Name"] == "org.gnome.Shell.Extensions.GSConnect"
assert service["D-BUS Service"]["Exec"] == str(daemon)
for name in ["org.gnome.Shell.Extensions.GSConnect", "org.gnome.Shell.Extensions.GSConnect.Preferences"]:
    desktop = configparser.ConfigParser(interpolation=None)
    desktop.read(gsconnect / f"share/applications/{name}.desktop")
    executable = shlex.split(desktop["Desktop Entry"]["Exec"])[0]
    assert shutil.which(executable) is not None, executable

native_host = extension / "service/nativeMessagingHost.js"
for path in [
    "etc/chromium/native-messaging-hosts",
    "etc/opt/chrome/native-messaging-hosts",
    "lib/mozilla/native-messaging-hosts",
]:
    manifest = json.loads((gsconnect / path / "org.gnome.shell.extensions.gsconnect.json").read_text())
    assert manifest["path"] == str(native_host), manifest

bus_name = "org.gnome.Shell.Extensions.GSConnect"
try:
    activation = subprocess.run([
        "gdbus", "call", "--session", "--timeout", "15", "--dest", bus_name,
        "--object-path", "/org/gnome/Shell/Extensions/GSConnect",
        "--method", "org.freedesktop.DBus.ObjectManager.GetManagedObjects",
    ], capture_output=True, text=True, timeout=20)
    assert activation.returncode == 0, (activation.returncode, activation.stdout, activation.stderr)
    print("PASS GSConnect system-package D-Bus activation: real daemon ObjectManager responds under Xvfb", flush=True)

    request = json.dumps({"type": "devices"}).encode()
    host = subprocess.run([str(native_host)], input=struct.pack("=I", len(request)) + request,
                          capture_output=True, timeout=20)
    assert host.returncode == 0, (host.returncode, host.stderr.decode(errors="replace"))
    messages = []
    output = host.stdout
    while output:
        assert len(output) >= 4, output
        length = struct.unpack("=I", output[:4])[0]
        assert len(output) >= length + 4, output
        messages.append(json.loads(output[4:length + 4]))
        output = output[length + 4:]
    assert {"type": "connected", "data": True} in messages, (messages, host.stderr.decode(errors="replace"))
    assert {"type": "devices", "data": []} in messages, (messages, host.stderr.decode(errors="replace"))
    print("PASS GSConnect native-host launch: real framed browser protocol and private D-Bus connection", flush=True)
finally:
    subprocess.run(["gapplication", "action", bus_name, "quit"], timeout=10, check=False)
