const { execFileSync } = require('node:child_process');
const { accessSync, constants, symlinkSync } = require('node:fs');
const { join } = require('node:path');
const manifest = require('./package.json');

function requireLockedVersion(argument, name) {
  const requested = process.env[argument];
  const locked = manifest.dependencies[name];
  if (requested !== undefined && requested !== locked) {
    throw new Error(`${argument} must match ${name}@${locked}. Update deploy/worker-cli/package.json and package-lock.json together to change versions.`);
  }
}

requireLockedVersion('CODEX_VERSION', '@openai/codex');
requireLockedVersion('OPENCODE_VERSION', 'opencode-ai');

// Use the baseline build on x64 so the result does not depend on the builder's AVX2 support.
const opencodePackages = {
  'linux-x64': 'opencode-linux-x64-baseline',
  'linux-arm64': 'opencode-linux-arm64',
};
const platform = `${process.platform}-${process.arch}`;
const opencodePackage = opencodePackages[platform];
if (!opencodePackage) {
  throw new Error(`Unsupported worker platform: ${platform}. Use linux/amd64 or linux/arm64.`);
}

execFileSync('npm', [
  'ci', '--omit=dev', '--include=optional', '--ignore-scripts', '--no-audit', '--no-fund',
  '--registry=https://registry.npmjs.org', '--cache=/tmp/worker-cli-npm-cache',
], { cwd: __dirname, stdio: 'inherit' });

const codex = join(__dirname, 'node_modules', '.bin', 'codex');
// The opencode-ai npm shim requires a postinstall that can fetch outside the lock.
const opencode = join(__dirname, 'node_modules', opencodePackage, 'bin', 'opencode');
for (const [name, executable] of Object.entries({ codex, opencode })) {
  accessSync(executable, constants.X_OK);
  symlinkSync(executable, join('/usr/local/bin', name));
}
