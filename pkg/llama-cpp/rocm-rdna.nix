{
  lib,
  stdenv,
  fetchFromGitHub,
  fetchurl,
  cmake,
  ctestCheckHook,
  gitMinimal,
  ninja,
  openssl,
  pkg-config,
  rocmPackages,
  rocmGpuTargets,
}:

let
  baseRev = "81a22ceb7bf3026860664cc08d8918849c7ad65d";
  buildNumber = "12866";
  boostRevision = "r400";
  boostRelease = "v18-${builtins.substring 0 9 baseRev}-${boostRevision}";
  rdnaPatch = fetchurl {
    url = "https://github.com/stew675/llama-cpp-rdna-boosts/releases/download/${boostRelease}/rdna-boosts-all.patch";
    hash = "sha256-mDdGyVy2htaMp9KdBmpXdHQGepodSocFqs75Fq2f2v4=";
  };
in
stdenv.mkDerivation {
  pname = "llama-cpp-rocm-rdna";
  version = "b${buildNumber}-${boostRevision}";

  src = fetchFromGitHub {
    owner = "ggml-org";
    repo = "llama.cpp";
    rev = baseRev;
    hash = "sha256-SXhmsRWF3ZzMxWJTdcPtEhPadKSIoAlTV63J3EEuNmM=";
  };

  strictDeps = true;
  nativeBuildInputs = [ cmake gitMinimal ninja pkg-config ];
  buildInputs = [ openssl ] ++ (with rocmPackages; [ clr hipblas rocblas ]);

  # The release is a Git diff with renames. Apply it before our grammar fix.
  postPatch = ''
    git apply --whitespace=nowarn ${rdnaPatch}
    git apply ${./json-schema-regex-shorthand.patch}
  '';

  cmakeFlags = with lib; [
    (cmakeBool "GGML_NATIVE" false)
    (cmakeBool "GGML_HIP" true)
    (cmakeFeature "CMAKE_HIP_COMPILER" "${rocmPackages.clr.hipClangPath}/clang++")
    (cmakeFeature "CMAKE_HIP_ARCHITECTURES" (concatStringsSep ";" rocmGpuTargets))
    (cmakeBool "LLAMA_BUILD_EXAMPLES" false)
    (cmakeBool "LLAMA_BUILD_SERVER" true)
    # Build the API server without fetching or embedding Llama Chat.
    (cmakeBool "LLAMA_BUILD_UI" false)
    (cmakeBool "LLAMA_USE_PREBUILT_UI" false)
    (cmakeBool "LLAMA_OPENSSL" true)
    (cmakeFeature "LLAMA_BUILD_NUMBER" buildNumber)
    (cmakeFeature "LLAMA_BUILD_COMMIT" (builtins.substring 0 9 baseRev))
  ];

  doCheck = true;
  dontUseNinjaCheck = true;
  nativeCheckInputs = [ ctestCheckHook ];
  # Gate the local grammar patch here; HIP model tests need a separate GPU run.
  ctestFlags = [ "--no-tests=error" "-R" "^(test-grammar-integration|test-json-schema-to-grammar)$" ];

  meta = {
    description = "llama.cpp API server and tools with HIP and RDNA Boosts";
    homepage = "https://github.com/stew675/llama-cpp-rdna-boosts";
    license = lib.licenses.mit;
    mainProgram = "llama-server";
    platforms = lib.platforms.linux;
  };
}
