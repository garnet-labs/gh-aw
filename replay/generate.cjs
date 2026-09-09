// Execute the actual upstream generator, not a copied DNS template.
// Only the TypeScript loader is ours; every upstream module stays byte-identical.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const Module = require('node:module');
const ts = require('./tools/node_modules/typescript');
const root = path.resolve(__dirname, '..');
process.env.NODE_PATH = path.join(__dirname, 'tools/node_modules');
Module._initPaths();
require.extensions['.ts'] = (module, filename) => {
  const text = fs.readFileSync(filename, 'utf8');
  const { outputText, diagnostics } = ts.transpileModule(text, {
    compilerOptions: { target: ts.ScriptTarget.ES2020,
      module: ts.ModuleKind.CommonJS, esModuleInterop: true },
    fileName: filename, reportDiagnostics: true
  });
  if ((diagnostics || []).some(d => d.category === ts.DiagnosticCategory.Error))
    throw new Error('TypeScript syntax diagnostic: ' + filename);
  module._compile(outputText, filename);
};
const pins = require('./pins.json');
const input = { domains: ['allowed.replay.test'], port: 3128,
  dnsServers: [pins.namespace.primary, pins.namespace.fallback] };
const hash = b => crypto.createHash('sha256').update(b).digest('hex');
const output = path.join(root, 'evidence', 'configs');
fs.mkdirSync(output, { recursive: true });
const manifest = { input, generator: 'src/squid/config-generator.ts:generateSquidConfig',
  typescript: ts.version, configs: {} };
for (const [variant, commit] of Object.entries(pins.source)) {
  const source = path.join(root, 'upstream', variant);
  const { generateSquidConfig } = require(path.join(source, 'src/squid/config-generator.ts'));
  const config = generateSquidConfig(input);
  // Preserve raw output and declare identical, narrow fixture adaptations.
  fs.writeFileSync(path.join(output, `${variant}.conf`), config);
  const anchor = 'acl localnet src 10.0.0.0/8';
  if (config.split(anchor).length !== 2 ||
      config.split('http_port [::]:3128').length !== 2)
    throw new Error('Unexpected upstream config shape; refusing adaptation');
  if (/^visible_hostname /m.test(config))
    throw new Error('Unexpected upstream visible_hostname; refusing override');
  const runtimeConfig = 'visible_hostname squid.replay.test\n' + config.replace(anchor,
    anchor + '\n# Harness-only: admit the isolated synthetic client, after domain filtering\n' +
    'acl localnet src 127.77.0.20/32')
    // Exact pattern of pinned entrypoint.sh line 22; all anchors explicitly
    // disable IPv6 consistently, rather than depend on Docker daemon defaults.
    .replace(/^http_port \[::\]:.*\n/gm, '');
  fs.writeFileSync(path.join(output, `${variant}.runtime.conf`), runtimeConfig);
  const used = Object.keys(require.cache).filter(p => p.startsWith(source + path.sep));
  manifest.configs[variant] = { commit, sha256: hash(config),
    runtime_sha256: hash(runtimeConfig),
    adaptations: [
      {kind: 'fixture_client_admission', added: 'acl localnet src 127.77.0.20/32',
       rationale: 'Only the synthetic loopback client is admitted to existing trusted-source rule; domain denial rules unchanged'},
      {kind: 'upstream_ipv6_disabled_normalization',
       removed_pattern: '^http_port \\[::\\]:', namespace_disable_ipv6: 1,
       source: 'containers/squid/entrypoint.sh:19-23'},
      {kind: 'deterministic_proxy_identity', added: 'visible_hostname squid.replay.test',
       rationale: 'Avoid libc hostname DNS during Squid configuration finalization in an offline namespace; no resolver/domain policy change',
       source: 'https://github.com/squid-cache/squid/blob/SQUID_7_6/src/tools.cc'}
    ],
    directives: config.split('\n').filter(l =>
      /^(dns_nameservers|dns_timeout|dns_retransmit_interval|negative_dns_ttl) /.test(l)),
    used_source_sha256: Object.fromEntries(used.map(p =>
      [path.relative(source, p), hash(fs.readFileSync(p))])) };
}
fs.writeFileSync(path.join(output, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
console.log(JSON.stringify(manifest, null, 2));
