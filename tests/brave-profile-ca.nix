{ pkgs }:

let
  browserControlPython = pkgs.python3.withPackages (python: [ python.websockets ]);
  closeBrowser = pkgs.writeText "profile-ca-close-browser.py" ''
    import asyncio
    import json
    import urllib.request
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed

    CONTROL_TIMEOUT = 10

    async def close_browser():
        with urllib.request.urlopen("http://127.0.0.1:9222/json/version", timeout=CONTROL_TIMEOUT) as response:
            endpoint = json.load(response)["webSocketDebuggerUrl"]
        async with connect(endpoint, open_timeout=CONTROL_TIMEOUT) as connection:
            await connection.send(json.dumps({"id": 1, "method": "Browser.close"}))
            try:
                result = json.loads(await asyncio.wait_for(connection.recv(), timeout=CONTROL_TIMEOUT))
                assert result["id"] == 1 and "error" not in result, result
            except ConnectionClosed:
                print("CDP closed after the close request; shutdown is verified separately")

    asyncio.run(close_browser())
  '';
  caExtensions = pkgs.writeText "profile-ca-intermediate.ext" ''
    basicConstraints=critical,CA:TRUE,pathlen:0
    keyUsage=critical,keyCertSign,cRLSign
    subjectKeyIdentifier=hash
    authorityKeyIdentifier=keyid,issuer
  '';
  serverExtensions = pkgs.writeText "profile-ca-server.ext" ''
    basicConstraints=critical,CA:FALSE
    keyUsage=critical,digitalSignature
    extendedKeyUsage=serverAuth
    subjectAltName=IP:127.0.0.1
    authorityKeyIdentifier=keyid,issuer
  '';
  archives = pkgs.writeText "profile-ca-archives.py" ''
    import io
    from pathlib import Path
    import tarfile

    directory = Path("/run/cert-fixture")
    names = ["root.pem", "other-root.pem", "intermediate.pem"]
    combined = b"".join((directory / name).read_bytes() for name in names)
    with tarfile.open(directory / "certs.tgz", "w:gz") as archive:
        for name in names:
            archive.add(directory / name, arcname="ca/" + name)
        entry = tarfile.TarInfo("ca/combined.pem")
        entry.size = len(combined)
        archive.addfile(entry, io.BytesIO(combined))
    with tarfile.open(directory / "other-only.tgz", "w:gz") as archive:
        archive.add(directory / "other-root.pem", arcname="other-root.pem")
    for name, member, contents in [
        ("traversal", "../root.pem", (directory / "root.pem").read_bytes()),
        ("private-key", "ca/root.key", (directory / "root.key").read_bytes()),
        ("leaf", "ca/leaf.pem", (directory / "leaf.pem").read_bytes()),
    ]:
        with tarfile.open(directory / (name + ".tgz"), "w:gz") as archive:
            entry = tarfile.TarInfo(member)
            entry.size = len(contents)
            archive.addfile(entry, io.BytesIO(contents))
    with tarfile.open(directory / "symlink.tgz", "w:gz") as archive:
        entry = tarfile.TarInfo("ca/root.pem")
        entry.type = tarfile.SYMTYPE
        entry.linkname = "/etc/passwd"
        archive.addfile(entry)
  '';
  server = pkgs.writeText "profile-ca-server.py" ''
    import http.server
    import ssl

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>profile-ca-ok</body></html>")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/run/cert-fixture/leaf.pem", "/run/cert-fixture/leaf.key")
    listener = http.server.HTTPServer(("127.0.0.1", 8443), Handler)
    listener.socket = context.wrap_socket(listener.socket, server_side=True)
    listener.serve_forever()
  '';
in
pkgs.testers.runNixOSTest {
  name = "brave-profile-ca";
  requiredFeatures.kvm = false;
  qemu.forceAccel = false;
  nodes.machine = { ... }: {
    # Probes use only loopback; DHCP/SLAAC changes would abort certificate loads.
    networking.useDHCP = false;
    networking.interfaces.eth0.useDHCP = false;
    networking.enableIPv6 = false;
    users.users.browser.isNormalUser = true;
    programs.firejail.enable = true;
    environment.systemPackages = [ pkgs.openssl pkgs.python3 ];
    virtualisation.memorySize = 1536;
    systemd.services.cert-fixture = {
      wantedBy = [ "multi-user.target" ];
      path = [ pkgs.openssl pkgs.python3 ];
      serviceConfig.RuntimeDirectory = "cert-fixture";
      script = ''
        set -euo pipefail
        umask 077
        cd /run/cert-fixture
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
          -keyout root.key -out root.pem -days 2 -subj /CN=Profile-Test-Root \
          -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign
        openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
          -keyout intermediate.key -out intermediate.csr -subj /CN=Profile-Test-Intermediate
        openssl x509 -req -in intermediate.csr -CA root.pem -CAkey root.key \
          -CAcreateserial -out intermediate.pem -days 2 -extfile ${caExtensions}
        openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
          -keyout leaf.key -out leaf.csr -subj /CN=127.0.0.1
        openssl x509 -req -in leaf.csr -CA intermediate.pem -CAkey intermediate.key \
          -CAcreateserial -out leaf.pem -days 2 -extfile ${serverExtensions}
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
          -keyout other-root.key -out other-root.pem -days 2 -subj /CN=Profile-Test-Other-Root \
          -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign
        python3 ${archives}
        chmod 644 root.pem other-root.pem intermediate.pem leaf.pem *.tgz
        exec python3 ${server}
      '';
    };
  };

  # Behavioral-Active Effectual Good-Communication; real browser trust isolation.
  testScript = ''
    from datetime import timedelta

    start_all()
    machine.wait_for_unit("cert-fixture.service")
    machine.wait_for_open_port(8443)
    brave = "runuser -u browser -- ${pkgs.brave}/bin/brave --headless=new --incognito --disable-gpu --disable-background-networking --no-first-run --no-default-browser-check --timeout=10000"
    address = " --dump-dom https://127.0.0.1:8443"
    target = "/home/browser/netbird-profile"
    control = "/home/browser/control-profile"
    before = machine.succeed(brave + " --user-data-dir=" + target + address + " 2>&1", timeout=timedelta(seconds=30))
    assert "profile-ca-ok" not in before and "ERR_CERT_AUTHORITY_INVALID" in before, before
    machine.succeed("test ! -L " + target + "/SingletonLock")
    importer = "runuser -u browser -- ${pkgs.python3}/bin/python3 ${../pkg/nslaunch/brave-profile-ca-import.py} --user-data-dir=" + target + " --root=/run/cert-fixture/root.pem --intermediate=/run/cert-fixture/intermediate.pem"
    machine.succeed(importer + " --backup=/home/browser/cert-before.sqlite")
    trusted = machine.succeed(brave + " --user-data-dir=" + target + address, timeout=timedelta(seconds=30))
    assert ">profile-ca-ok<" in trusted
    untrusted = machine.succeed(brave + " --user-data-dir=" + control + address + " 2>&1", timeout=timedelta(seconds=30))
    assert "profile-ca-ok" not in untrusted and "ERR_CERT_AUTHORITY_INVALID" in untrusted

    machine.succeed("runuser -u browser -- ln -s fixture-lock " + target + "/SingletonLock")
    machine.fail(importer + " --backup=/home/browser/locked.sqlite")
    machine.fail("test -e /home/browser/locked.sqlite")
    machine.succeed("rm " + target + "/SingletonLock")
    machine.succeed("test $(stat -c %a /home/browser/cert-before.sqlite) = 600")

    archive_target = "/home/browser/archive-profile"
    archive_before = machine.succeed(brave + " --user-data-dir=" + archive_target + address + " 2>&1", timeout=timedelta(seconds=30))
    assert "ERR_CERT_AUTHORITY_INVALID" in archive_before
    archive_importer = "runuser -u browser -- ${pkgs.python3}/bin/python3 ${../pkg/nslaunch/brave-profile-ca-import.py} --user-data-dir=" + archive_target + " --archive=/run/cert-fixture/certs.tgz"
    imported = machine.succeed(archive_importer + " --backup=/home/browser/archive-before.sqlite")
    assert "2 trusted roots and 1 chain-only intermediates" in imported
    archive_trusted = machine.succeed(brave + " --user-data-dir=" + archive_target + address, timeout=timedelta(seconds=30))
    assert ">profile-ca-ok<" in archive_trusted
    for invalid in ["traversal", "symlink", "private-key", "leaf"]:
        machine.fail(archive_importer.replace("certs.tgz", invalid + ".tgz") + " --backup=/home/browser/" + invalid + ".sqlite")
        machine.fail("test -e /home/browser/" + invalid + ".sqlite")

    managed_target = "/home/browser/managed-profile"
    managed = "runuser -u browser -- ${pkgs.python3}/bin/python3 ${../pkg/nslaunch/brave-profile-ca-import.py} --managed --user-data-dir=" + managed_target
    archive = "/run/cert-fixture/certs.tgz"
    prepared = managed + " --archive=" + archive + " --archive-sha256=$(sha256sum " + archive + " | cut -d' ' -f1)"
    machine.succeed("test ! -e " + managed_target)
    machine.succeed(prepared)
    managed_brave = "${pkgs.brave}/bin/brave --headless=new --incognito --disable-gpu --disable-background-networking --no-first-run --no-default-browser-check --timeout=10000 --user-data-dir=" + managed_target
    managed_trusted = machine.succeed(prepared + " --launch " + managed_brave + address, timeout=timedelta(seconds=30))
    assert ">profile-ca-ok<" in managed_trusted
    jailed = prepared + " --launch /run/wrappers/bin/firejail --quiet --noprofile -- " + managed_brave + address
    jailed_trusted = machine.succeed(jailed, timeout=timedelta(seconds=30))
    assert ">profile-ca-ok<" in jailed_trusted
    held_brave = managed_brave.replace(" --timeout=10000", "") + " --remote-debugging-port=9222"
    machine.succeed(prepared + " --launch " + held_brave + " https://127.0.0.1:8443 >/run/managed-browser.log 2>&1 & echo $! >/run/managed-launcher.pid")
    machine.wait_for_open_port(9222)
    machine.wait_until_succeeds("test -L " + managed_target + "/SingletonLock")
    active = machine.succeed(prepared)
    assert "verification is deferred" in active
    machine.succeed("${browserControlPython}/bin/python3 ${closeBrowser}")
    machine.wait_until_succeeds("test ! -L " + managed_target + "/SingletonLock")
    machine.wait_until_succeeds("! kill -0 $(cat /run/managed-launcher.pid) 2>/dev/null")
    control_after = machine.succeed(brave + " --user-data-dir=" + control + address + " 2>&1", timeout=timedelta(seconds=30))
    assert "ERR_CERT_AUTHORITY_INVALID" in control_after
    reduced = prepared.replace("certs.tgz", "other-only.tgz")
    machine.succeed(reduced)
    revoked = machine.succeed(reduced + " --launch " + managed_brave + address + " 2>&1", timeout=timedelta(seconds=30))
    assert "profile-ca-ok" not in revoked and "ERR_CERT_AUTHORITY_INVALID" in revoked
  '';
}
