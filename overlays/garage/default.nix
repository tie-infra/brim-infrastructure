# Upgrade Garage 2.x from 2.5.0 (locked nixos-26.05) to 2.6.0 with the official
# embedded Web Admin UI (`webadmin` feature + `garage-webadmin` static bundle).
# Remove this overlay once the locked Nixpkgs input ships Garage >= 2.6.0 with
# `webadmin` enabled.
final: prev:
let
  version = "2.6.0";
  src = final.fetchFromGitea {
    domain = "git.deuxfleurs.fr";
    owner = "Deuxfleurs";
    repo = "garage";
    tag = "v${version}";
    hash = "sha256-Tabc1LHCY5vAmRba5YsOPh+bKhU+Xn8Fc3LUdVgIuFE=";
  };
in
{
  garage_2 = prev.garage_2.overrideAttrs (old: {
    inherit version src;

    cargoDeps = final.rustPlatform.fetchCargoVendor {
      inherit src;
      name = "garage-${version}-vendor";
      hash = "sha256-CHOpkA4JZX9ZxLScKW3XsGVp4zFBXHFXmUFcY07tRJg=";
    };

    # buildRustPackage copies buildFeatures into cargoBuildFeatures /
    # cargoCheckFeatures before mkDerivation, so overrideAttrs must update
    # those hook attributes directly.
    buildFeatures = (old.buildFeatures or [ ]) ++ [ "webadmin" ];
    cargoBuildFeatures = (old.cargoBuildFeatures or [ ]) ++ [ "webadmin" ];
    cargoCheckFeatures = (old.cargoCheckFeatures or [ ]) ++ [ "webadmin" ];

    env = (old.env or { }) // {
      GARAGE_WEBADMIN_DIST = final.garage-webadmin;
    };

    postInstall = (old.postInstall or "") + ''
      "$out/bin/garage" --version | grep -q 'webadmin'
    '';
  });
}
