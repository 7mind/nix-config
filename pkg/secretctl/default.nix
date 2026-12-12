{
  lib,
  stdenv,
  writeShellApplication,
  python3,
  age,
  git,
  age-plugin-tpm,
}:

writeShellApplication {
  name = "secretctl";
  runtimeInputs = [
    age
    git
  ]
  ++ lib.optionals stdenv.hostPlatform.isLinux [ age-plugin-tpm ];
  # Like setup, use the caller's Nix so it matches the local daemon and store.
  text = ''
    exec ${python3}/bin/python3 ${./.}/secretctl.py "$@"
  '';
  meta.description = "Scoped age secret rekey, editing, and TPM enrollment for configuration flakes";
}
