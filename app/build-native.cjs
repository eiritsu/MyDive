"use strict";
const fs = require("node:fs");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { Arch, Platform, Packager, build } = require("electron-builder");
const windows = process.platform === "win32";
const { version } = require("./package.json");
const root = path.resolve(__dirname, "..");
const output = `dist-${windows ? "win" : "mac"}-${version}`;
const exe = windows ? "python.exe" : "bin/python3.12";
const site = windows ? "Lib/site-packages" : "lib/python3.12/site-packages";
const check = process.argv.includes("--check");
function run(command, args) {
  const proc = spawnSync(command, args, { cwd: root, stdio: "inherit", windowsHide: true });
  if (proc.error) throw proc.error;
  if (proc.status !== 0) throw Error("Runtime build or validation failed");
}

async function main() {
  if (!(windows && process.arch === "x64" || process.platform === "darwin" && process.arch === "arm64")) {
    throw Error("Build on the native Windows x64 or macOS arm64 host");
  }
  const config = {
    extraMetadata: { version }, directories: { output },
    win: { signExecutable: false },
    nsis: { runAfterFinish: false, artifactName: "MyDive-${version}-win-${arch}-Setup.${ext}" },
    mac: { artifactName: "MyDive-${version}-${arch}.${ext}" },
  };
  const options = {
    targets: windows ? Platform.WINDOWS.createTarget("nsis", Arch.x64) : Platform.MAC.createTarget("dmg", Arch.arm64),
    publish: "never", config,
  };
  if (check) {
    await new Packager(options).validateConfig();
    console.log("Validated", version, process.platform, process.arch);
    return;
  }
  const py = path.join(root, windows ? ".venv-win/Scripts/python.exe" : ".venv/bin/python");
  const work = fs.mkdtempSync(path.join(root, ".build-runtime-"));
  const runtime = path.join(work, "runtime");
  try {
    run(py, ["-I", "-B", "scripts/bundle-runtime.py", runtime]);
    config.extraResources = [{ from: runtime, to: "runtime", filter: ["**/*", "!**/__pycache__/**", "!**/*.pyc"] }];
    if (windows) config.extraResources.push({ from: "../WINDOWS.md", to: "WINDOWS.md" });
    config.afterPack = async ({ appOutDir }) => {
      const res = path.join(appOutDir, windows ? "resources" : "MyDive.app/Contents/Resources");
      const tree = path.join(res, "runtime");
      fs.accessSync(path.join(tree, site, "mydive/tested_models.json"));
      run(path.join(tree, exe), ["-I", "-B", "-X", "utf8", "-c",
        "import mydive.cli, mydive.desktop_api, onnxruntime, sys, pathlib; assert pathlib.Path(mydive.cli.__file__).is_relative_to(sys.prefix)"]);
      if (!windows) {
        // Prefer an explicit or local Code Signing certificate so macOS TCC
        // permissions survive rebuilds; fall back to ad-hoc "-" when none exists.
        let identity = process.env.MYDIVE_CODESIGN_IDENTITY || "";
        if (!identity) {
          const found = spawnSync("/usr/bin/security", ["find-identity", "-v", "-p", "codesigning"], { encoding: "utf8" });
          const text = found.stdout || "";
          const m = text.match(/"(MyDive Local Sign[^"]*|Developer ID Application:[^"]*)"/);
          identity = m ? m[1] : "-";
        }
        const application = path.join(appOutDir, "MyDive.app");
        const signer = "/usr/bin/codesign";
        const sign = ["--force", "--sign", identity, "--timestamp=none"];
        console.log("Signing MyDive.app with identity:", identity);
        run(signer, [...sign, "--identifier", "ai.mydive.app.runtime", path.join(tree, exe)]);
        run(signer, [...sign, "--deep", application]);
        run(signer, ["--verify", "--strict", "--deep", '-R=identifier "ai.mydive.app"', application]);
      }
    };
    console.log((await build(options)).join("\n"));
  } finally {
    if (path.dirname(work) === root && path.basename(work).startsWith(".build-runtime-") && fs.realpathSync(work) === work) {
      fs.rmSync(work, { recursive: true, force: true });
    }
  }
}
main().catch(e => { console.error(e.message); process.exitCode = 1; });
