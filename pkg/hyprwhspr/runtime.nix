{
  lib,
  stdenvNoCC,
  stdenv,
  fetchurl,
  autoPatchelfHook,
  vulkan-loader,
  curl,
  openssl,
}:

let
  release = "b13171";
  runtime =
    device: filename: hash:
    stdenvNoCC.mkDerivation {
      pname = "hyprwhspr-llama-${device}";
      version = release;
      src = fetchurl {
        url = "https://github.com/ggml-org/llama.cpp/releases/download/${release}/${filename}";
        sha256 = hash;
      };
      nativeBuildInputs = [ autoPatchelfHook ];
      buildInputs = [
        stdenv.cc.cc.lib
        curl
        openssl
      ]
      ++ lib.optional (device == "vulkan") vulkan-loader;
      dontBuild = true;
      installPhase = ''
        runHook preInstall
        mkdir -p "$out"
        cp -a llama-server *.so* LICENSE "$out/"
        runHook postInstall
      '';
      meta = {
        license = lib.licenses.mit;
        platforms = [ "x86_64-linux" ];
      };
    };
in
{
  cpu =
    runtime "cpu" "llama-b13171-bin-ubuntu-x64.tar.gz"
      "9dfd06783e12d2d03db426fa77497f380acea847b8b3ce1c24b9d6b11b401e9b";
  vulkan =
    runtime "vulkan" "llama-b13171-bin-ubuntu-vulkan-x64.tar.gz"
      "40233e459624654c2d05cc4e43df51c3072be4ac255e3d83e69380fe1a2708b0";
}
