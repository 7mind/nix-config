{ runCommand, bash, git, openssh, python3, shellcheck-minimal, setup }:

let
  metaLines = import ../meta-lines.nix;
  hostLines = import ../host-lines.nix;
  signingKeyLine = import ../signing-key-line.nix;
in
# The functions setup hands to nix eval, on metadata of every shape the
# README allows. Evaluated with the check, not built: test_setup.py only sees
# stand-ins for nix, which do not apply them.
assert metaLines { } == "";
assert metaLines {
  "alice@here-x86_64" = { username = "alice"; hostname = "here"; };
  "bob@here-x86_64" = {
    username = "bob";
    hostname = "here";
    platform = "linux";
    systemProfile.installer = "bin/install";
    # Read for one profile at a time, never with the listing.
    signingKey = throw "the listing must not read a signing key";
  };
} == "alice@here-x86_64\talice\there\tunknown\t\nbob@here-x86_64\tbob\there\tlinux\tbin/install\n";
assert hostLines {
  here = { platform = "linux"; group = "fleet"; fqn = null; };
  mac = { platform = "darwin"; group = "fleet"; fqn = "mac.example"; };
} == "here\tlinux\tfleet\t\nmac\tdarwin\tfleet\tmac.example\n";
assert signingKeyLine { username = "alice"; hostname = "here"; } == "";
assert signingKeyLine { signingKey = null; } == "";
assert signingKeyLine { signingKey = { secretKeyFile = "/keys/here.secret"; publicKey = "here-1:AAAA"; }; }
  == "/keys/here.secret\there-1:AAAA";
runCommand "setup-tests" {
  # ssh-agent: one test gives resock a live agent to find.
  nativeBuildInputs = [ bash git openssh python3 shellcheck-minimal ];
  # The package as it ships, not the text it is made from.
  SETUP = "${setup}/bin/setup";
} ''
  shellcheck "$SETUP"
  python3 -m unittest discover -s ${../.}/tests -v
  touch $out
''
