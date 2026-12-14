import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

// Exercise the generated site, including the localized sidebar and MDX links.
for (const prefix of ['', '/pt-BR']) {
  const page = path => readFileSync(new URL(`../build${prefix}/${path}index.html`, import.meta.url), 'utf8');
  const target = (html, attribute, value) => {
    const values = Array.from(html.matchAll(new RegExp(`\\s${attribute}=(?:"([^"]*)"|([^\\s>]+))`, 'g')), match => match[1] ?? match[2]);
    assert.ok(values.includes(value), `Missing ${attribute}=${value}`);
  };
  const docs = `${prefix}/docs/`;

  test(`${prefix || 'en'} offers the public Desktop installers and both first-use paths`, () => {
    const home = page('');
    const desktop = page('docs/installation/desktop/');
    const steps = page('docs/first-steps/');
    target(home, 'href', docs + 'installation/desktop/');
    target(home, 'href', docs + 'first-steps/');
    target(desktop, 'href', 'https://github.com/toposync/toposync/releases/latest');
    for (const id of ['windows', 'mac', 'ubuntu', 'verify', 'open']) target(desktop, 'id', id);
    for (const suffix of ['.exe', '-mac.sh', '-linux.sh', '-SHA256SUMS.txt']) {
      assert.ok(desktop.includes('Toposync-Desktop' + suffix), suffix);
    }
    assert.doesNotMatch(desktop, /Toposync-(?:Setup\.exe|(?:linux|mac)\.sh)/);
    target(desktop, 'href', docs + 'first-steps/#recommended-order');
    target(steps, 'id', 'recommended-order');
    target(steps, 'href', docs + 'first-steps/add-walls-and-areas/#first-room');
    target(page('docs/first-steps/add-walls-and-areas/'), 'id', 'first-room');
    target(page('docs/cameras/camera-mapping/'), 'href', docs + 'first-steps/first-notification/');
    target(page('docs/first-steps/first-notification/'), 'id', 'test-the-notification');
    const labels = prefix ? ['Instalação', 'Primeiros passos', 'Solução de problemas'] : ['Installation', 'First steps', 'Troubleshooting'];
    for (const label of labels) assert.ok(desktop.includes(`>${label}<`), label);
  });
}

for (const prefix of ['', '/pt-BR']) {
  const page = name => readFileSync(new URL(`../build${prefix}/docs/${name}/index.html`, import.meta.url), 'utf8');
  test(`${prefix || 'en'} exposes the dedicated installation and release checks`, () => {
    const guide = page('installation/proxmox-docker-cuda');
    assert.match(guide, /<h2[^>]* id=(?:"acceptance"|acceptance)(?: |>)/);
    for (const marker of ['daemon-reload', 'CUDAExecutionProvider', 'nvidia-cdi-refresh.service', 'MatMul']) {
      assert.ok(guide.includes(marker), marker);
    }
    const link = `${prefix}/docs/installation/proxmox-docker-cuda/`;
    for (const name of ['installation/docker', 'installation/docker-cuda', 'installation/home-assistant-addon', 'troubleshooting']) {
      const article = page(name).split('<article>')[1]?.split('</article>')[0];
      assert.ok(article?.includes(link), name);
    }
    assert.ok(page('installation/home-assistant-addon').includes('trusted_certificate'));
    const release = page('developers/release-process');
    assert.ok(release.includes('qualify_docker_cuda.py'));
    assert.ok(release.includes('TOPOSYNC_CUDA_PUBLIC_KEY'));
    assert.ok(!release.includes('--expect-cuda'));
  });
}
