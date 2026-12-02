{ cfg-meta, owner, group }: builtins.listToAttrs (map (name: {
  inherit name;
  value = { rekeyFile = "${cfg-meta.paths.secrets}/tester/${name}.age"; inherit owner group; mode = "0440"; };
}) [ "token" "second" ])
