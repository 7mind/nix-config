# searxng built from upstream master instead of the commit pinned in nixpkgs.
#
# nixpkgs tracks rolling master snapshots of searxng (version `0-unstable-…`),
# so repointing `src` is enough to ride master. Newer HTTP/browser and date
# parsing dependencies are private to SearXNG. The runtime list excludes
# cloudscraper, which is absent from upstream requirements.txt.
#
# To bump to a newer master commit: update `version`, `rev` and `hash` below.
# `hash` is the NAR hash of the fetched tree as reported by:
#   nix flake prefetch github:searxng/searxng/<rev> --json
final: prev:
let
  curlImpersonate = prev.callPackage ./curl-impersonate.nix {
    curl-impersonate = prev.curl-impersonate;
  };
  python = final.python3.override {
    packageOverrides = python-final: python-prev: {
      # SearXNG requires 6.0.4; keep the dependency private to this Python scope.
      pyyaml = python-prev.pyyaml.overridePythonAttrs (old: rec {
        version = "6.0.4";
        src = old.src.override {
          tag = version;
          hash = "sha256-7EKChsoRuDFyTlemqBNorX6IgoY4wD5n/4QzEMatL1o=";
        };
      });
      curl-cffi = (python-prev.curl-cffi.override {
        curl-impersonate = curlImpersonate;
      }).overridePythonAttrs (old: rec {
        version = "0.17.1";
        src = old.src.override {
          tag = "v${version}";
          hash = "sha256-nOuwzs+ABX5Nw/hgfEso0kYXoMsvWxBH19BZmiW2EVQ=";
        };
        patches = [ ./curl-cffi-use-system-libs.patch ];
        # curl-cffi uses certifi.where(); Nix's NSS 3.131.1 CA certificates
        # match certifi 2026.10.23's bundle, independently of the version metadata.
        pythonRelaxDeps = (old.pythonRelaxDeps or [ ]) ++ [ "certifi" ];
        nativeCheckInputs = old.nativeCheckInputs ++ [ python-final.jsonpath-ng ];
      });
      # SearXNG master requires 2.19.0, which builds with hatchling instead of
      # setuptools; keep the dependency private to this Python scope.
      babel = python-prev.babel.overridePythonAttrs (old: {
        version = "2.19.0";
        src = prev.fetchPypi {
          pname = "babel";
          version = "2.19.0";
          hash = "sha256-/d0su7rHwpmvPCiAviNgnDMb2U8JErrKbLCr/gVN/Cc=";
        };
        # babel 2.19.0 pins its build backend to hatchling~=1.27.0, which
        # nixpkgs has moved past.
        build-system = [
          (python-final.hatchling.overridePythonAttrs (hatchling: {
            version = "1.27.0";
            src = prev.fetchPypi {
              pname = "hatchling";
              version = "1.27.0";
              hash = "sha256-lxwpbZgZq7OBERL8UsepdRyNOBiY82Uzuxb5eR6UH9Y=";
            };
          }))
        ];
      });
      # Keep one markdown-it-py version in SearXNG's closure, including rich.
      markdown-it-py = python-prev.markdown-it-py.overridePythonAttrs (old: rec {
        version = "4.3.0";
        src = old.src.override {
          tag = "v${version}";
          hash = "sha256-vylvAQ9ciMKVEItlQ4BeoQumwsrr3nafNcnvAfshIFk=";
        };
      });
    };
  };
  # Only SearXNG requires dateutil 3; do not upgrade unrelated test dependencies.
  dateutil = python.pkgs.python-dateutil.overridePythonAttrs (old: {
    version = "3.0.0";
    propagatedBuildInputs = old.propagatedBuildInputs ++ [ python.pkgs.tzdata ];
    src = prev.fetchPypi {
      pname = "python_dateutil";
      version = "3.0.0";
      hash = "sha256-fryzwpqS886v55p6SKXEVnfp4AS77sV0KsC7sAVgt6I=";
    };
  });
in
{
  searxng = (prev.searxng.override { python3 = python; }).overrideAttrs (finalAttrs: previousAttrs: {
    version = "0-unstable-2026-12-11";

    src = previousAttrs.src.override {
      rev = "810901eb5506e1f62c0c57bf44c846e9361a78d0";
      hash = "sha256-C2Ypya6yARcL3KnqwLIAl+dI8AhRBwoC0hWS48TceuE=";
    };

    passthru = (previousAttrs.passthru or { }) // {
      # Master's requirements.txt, mapped onto the python package set.
      dependencies = with python.pkgs; [
        babel
        certifi
        curl-cffi
        flask
        flask-babel
        isodate
        jinja2
        lxml
        markdown-it-py
        msgspec
        pygments
        dateutil
        pyyaml
        typer
        typing-extensions
        valkey
        whitenoise
      ];
      # toPythonModule computes this from the pre-override dependency list.
      requiredPythonModules = python.pkgs.requiredPythonModules finalAttrs.passthru.dependencies;
    };

    # nixpkgs bakes its pinned version and source rev into searx/version_frozen.py
    # at eval time (the string is already interpolated), so regenerate it here
    # for the overridden version/rev — same body as nixpkgs' preBuild.
    preBuild =
      let
        inherit (prev.lib) concatStringsSep removePrefix splitString;
        versionString = concatStringsSep "." (
          map (removePrefix "0") (builtins.tail (splitString "-" (removePrefix "0-" finalAttrs.version)))
        );
        commitAbbrev = builtins.substring 0 8 finalAttrs.src.rev;
      in
      ''
        export SEARX_DEBUG="true";

        cat > searx/version_frozen.py <<EOF
        VERSION_STRING="${versionString}+${commitAbbrev}"
        VERSION_TAG="${versionString}+${commitAbbrev}"
        DOCKER_TAG="${versionString}-${commitAbbrev}"
        GIT_URL="https://github.com/searxng/searxng"
        GIT_BRANCH="master"
        EOF
      '';
  });
}
