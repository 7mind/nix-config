{ runCommand, bash, git, python3, setup }:

runCommand "setup-tests" {
  nativeBuildInputs = [ bash git python3 ];
  # The package as it ships, not the text it is made from.
  SETUP = "${setup}/bin/setup";
} ''
  python3 -m unittest discover -s ${./.} -v
  touch $out
''
