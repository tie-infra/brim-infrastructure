{
  buildNpmPackage,
  fetchFromGitea,
  lib,
  nodejs_24,
  runCommand,
}:
buildNpmPackage (finalAttrs: {
  pname = "garage-webadmin";
  version = "0.2.3";

  nodejs = nodejs_24;

  src = fetchFromGitea {
    domain = "git.deuxfleurs.fr";
    owner = "Deuxfleurs";
    repo = "garage-webadmin";
    tag = "v${finalAttrs.version}";
    hash = "sha256-hTqlI70P/zAvhbfPYvQYNzXXGrSiRKcIqJlV4WrFI5g=";
  };

  npmDepsHash = "sha256-0Prl8WwuP6sntxc2luN96Bpfmgk9RYodNMcpCtzCqr0=";
  npmBuildScript = "build:integrated";

  installPhase = ''
    runHook preInstall
    cp -r -- dist "$out"
    runHook postInstall
  '';

  __structuredAttrs = true;
  strictDeps = true;

  passthru.tests.dist =
    runCommand "garage-webadmin-dist-test"
      {
        webadmin = finalAttrs.finalPackage;
      }
      ''
        test -f "$webadmin/index.html"
        touch "$out"
      '';

  meta = {
    description = "Official web administration interface embedded in Garage";
    homepage = "https://git.deuxfleurs.fr/Deuxfleurs/garage-webadmin";
    license = lib.licenses.agpl3Only;
    maintainers = with lib.maintainers; [ tie ];
    platforms = lib.platforms.all;
  };
})
