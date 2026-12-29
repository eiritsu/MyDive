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

const MACHO_MAGICS = new Set([0xcffaedfe, 0xcefaedfe, 0xcafebabe, 0xfeedfacf, 0xfecaedfe, 0xbebafeca]);
function isMachO(filePath) {
  try {
    const st = fs.lstatSync(filePath);
    if (!st.isFile() || st.isSymbolicLink() || st.size < 4) return false;
    const fd = fs.openSync(filePath, "r");
    const buf = Buffer.alloc(4);
    try { fs.readSync(fd, buf, 0, 4, 0); } finally { fs.closeSync(fd); }
    return MACHO_MAGICS.has(buf.readUInt32LE(0)) || MACHO_MAGICS.has(buf.readUInt32BE(0));
  } catch {
    return false;
  }
}

function walkMachOs(dir) {
  const out = [];
  const stack = [dir];
  while (stack.length) {
    const cur = stack.pop();
    for (const ent of fs.readdirSync(cur, { withFileTypes: true })) {
      if (ent.isSymbolicLink()) continue;
      const full = path.join(cur, ent.name);
      if (ent.isDirectory()) stack.push(full);
      else if (ent.isFile() && isMachO(full)) out.push(full);
    }
  }
  out.sort((a, b) => b.split(path.sep).length - a.split(path.sep).length || a.localeCompare(b));
  return out;
}

function buildEntitlements(workDir, basePlistPath, addDisableLibVal) {
  let xml = basePlistPath && fs.existsSync(basePlistPath)
    ? fs.readFileSync(basePlistPath, "utf8")
    : `<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0">\n<dict>\n</dict>\n</plist>\n`;
  if (addDisableLibVal && !xml.includes("com.apple.security.cs.disable-library-validation")) {
    xml = xml.replace("</dict>", "  <key>com.apple.security.cs.disable-library-validation</key>\n  <true/>\n</dict>");
  }
  const dest = path.join(workDir, path.basename(basePlistPath || "runtime.entitlements.plist") + (addDisableLibVal ? ".adhoc" : ""));
  fs.writeFileSync(dest, xml, "utf8");
  return dest;
}

function signMacInsideOut(application, runtimeTree, workDir) {
  let identity = process.env.MYDIVE_CODESIGN_IDENTITY || "";
  if (!identity) {
    const found = spawnSync("/usr/bin/security", ["find-identity", "-v", "-p", "codesigning"], { encoding: "utf8" });
    const text = found.stdout || "";
    const m = text.match(/"(MyDive Local Sign[^"]*|Developer ID Application:[^"]*)"/);
    identity = m ? m[1] : "-";
  }
  const adhoc = identity === "-";
  const signer = "/usr/bin/codesign";
  const baseArgs = ["--force", "--options", "runtime", "--sign", identity, adhoc ? "--timestamp=none" : "--timestamp"];
  const appEnts = buildEntitlements(workDir, path.join(__dirname, "entitlements.mac.plist"), adhoc);
  const pyEnts = buildEntitlements(workDir, null, adhoc);

  console.log(`Signing MyDive.app inside-out (identity: ${identity}, hardened runtime)`);

  // 1. Bundled Python runtime & unpacked Node native addons: sign all nested .so/.dylib/.node deepest-first, then python3.12.
  const runtimeMachOs = walkMachOs(runtimeTree);
  const unpackedDir = path.join(application, "Contents", "Resources", "app.asar.unpacked");
  const unpackedMachOs = fs.existsSync(unpackedDir) ? walkMachOs(unpackedDir) : [];
  const runtimeExes = runtimeMachOs.filter((p) => path.basename(path.dirname(p)) === "bin");
  const runtimeLibs = [...runtimeMachOs.filter((p) => path.basename(path.dirname(p)) !== "bin"), ...unpackedMachOs];
  for (let i = 0; i < runtimeLibs.length; i += 64) {
    run(signer, [...baseArgs, ...runtimeLibs.slice(i, i + 64)]);
  }
  if (runtimeExes.length) {
    run(signer, [...baseArgs, "--entitlements", pyEnts, ...runtimeExes]);
  }

  // 2. Electron Frameworks & Helper apps: nested binaries/dylibs -> frameworks -> helpers.
  const fwDir = path.join(application, "Contents", "Frameworks");
  if (fs.existsSync(fwDir)) {
    const fwEntries = fs.readdirSync(fwDir);
    for (const name of fwEntries) {
      if (!name.endsWith(".framework")) continue;
      const fwPath = path.join(fwDir, name);
      const fwBinName = name.slice(0, -".framework".length);
      const inner = walkMachOs(fwPath).filter((p) => path.basename(p) !== fwBinName);
      for (let i = 0; i < inner.length; i += 64) {
        run(signer, [...baseArgs, ...inner.slice(i, i + 64)]);
      }
      run(signer, [...baseArgs, fwPath]);
    }
    for (const name of fwEntries) {
      if (!name.endsWith(".app")) continue;
      run(signer, [...baseArgs, "--entitlements", appEnts, path.join(fwDir, name)]);
    }
  }

  // 3. Outer MyDive.app bundle itself (no deprecated --deep).
  run(signer, [...baseArgs, "--entitlements", appEnts, application]);
  run(signer, ["--verify", "--strict", "--deep", '-R=identifier "ai.mydive.app"', application]);
  console.log(`Signed ${runtimeLibs.length} runtime libs, ${runtimeExes.length} runtime bins, and MyDive.app`);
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
    if (windows) {
      config.extraResources.push({ from: "../WINDOWS.md", to: "WINDOWS.md" });
      config.extraResources.push({ from: "assets/icon.ico", to: `app-icon-${version}.ico` });
    }
    config.afterPack = async ({ appOutDir }) => {
      const res = path.join(appOutDir, windows ? "resources" : "MyDive.app/Contents/Resources");
      const tree = path.join(res, "runtime");
      // Prune foreign-OS koffi native prebuilds inside unpacked node_modules before macOS signing
      const koffiDir = path.join(res, "app.asar.unpacked", "node_modules", "koffi", "build", "koffi");
      if (fs.existsSync(koffiDir)) {
        const keepPrefix = windows ? "win32_x64" : "darwin_";
        for (const ent of fs.readdirSync(koffiDir)) {
          if (!ent.startsWith(keepPrefix)) {
            fs.rmSync(path.join(koffiDir, ent), { recursive: true, force: true });
          }
        }
      }
      fs.accessSync(path.join(tree, site, "mydive/tested_models.json"));
      fs.accessSync(path.join(res, "app.asar.unpacked", "node_modules", "@mariozechner", "pi-coding-agent", "dist", "cli.js"));
      if (!windows) {
        signMacInsideOut(path.join(appOutDir, "MyDive.app"), tree, work);
      }
      run(path.join(tree, exe), ["-I", "-B", "-X", "utf8", "-c",
        "import mydive.cli, mydive.desktop_api, onnxruntime, sys, pathlib; assert pathlib.Path(mydive.cli.__file__).is_relative_to(sys.prefix)"]);
    };
    console.log((await build(options)).join("\n"));
  } finally {
    if (path.dirname(work) === root && path.basename(work).startsWith(".build-runtime-") && fs.realpathSync(work) === work) {
      fs.rmSync(work, { recursive: true, force: true });
    }
  }
}
main().catch(e => { console.error(e.message); process.exitCode = 1; });
