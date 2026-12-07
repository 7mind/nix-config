# HOST<TAB>PLATFORM<TAB>GROUP<TAB>FQDN, with the FQDN absent for a local host.
meta: builtins.concatStringsSep "" (map
  (name: let
    host = meta.${name};
    fqn = host.fqn or null;
  in "${name}\t${host.platform}\t${host.group}\t${if fqn == null then "" else fqn}\n")
  (builtins.attrNames meta))
