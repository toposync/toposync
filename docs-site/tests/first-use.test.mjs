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

  test(`${prefix || 'en'} offers the public Desktop installers and stable first-use links`, () => {
    const home = page('');
    const desktop = page('docs/installation/desktop/');
    const steps = page('docs/first-steps/');
    target(home, 'href', docs + 'installation/desktop/');
    target(home, 'href', docs + 'first-steps/');
    assert.ok(home.includes(prefix ? 'Crie seu primeiro espaço' : 'Create your first space'));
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

  test(`${prefix || 'en'} starts with a space and offers detection with or without mapping`, () => {
    const steps = page('docs/first-steps/');
    const camera = page('docs/first-steps/add-your-first-camera/');
    const mapping = page('docs/cameras/camera-mapping/');
    const notification = page('docs/first-steps/first-notification/');
    const overview = page('docs/cameras/overview/');
    target(steps, 'href', docs + 'first-steps/create-your-first-composition/');
    target(steps, 'id', 'start-small');
    target(camera, 'id', 'place-the-camera-in-the-composition');
    target(mapping, 'id', 'first-area');
    target(notification, 'href', docs + 'user-guide/interface-overview/#automatic-extension-check');
    const labels = prefix
      ? ['Configurações principais', 'Fontes da câmera', 'Panorâmica', 'Mapeamento', 'Fluxos e detecções']
      : ['Main settings', 'Camera sources', 'Panorama', 'Mapping', 'Flows and detections'];
    for (const label of labels) assert.ok(overview.includes(`>${label}<`), label);
    for (const [html, label] of [
      [steps, prefix ? 'Criar espaço' : 'Create space'],
      [camera, prefix ? 'Adicionar manualmente' : 'Add manually'],
      [mapping, prefix ? 'Calibrar câmera' : 'Calibrate camera'],
      [notification, prefix ? 'Detecção simples de pessoas' : 'Simple people detection'],
      [notification, prefix ? 'Pessoas e pets por proximidade' : 'People and pets by proximity'],
      [notification, prefix ? 'Ativar fluxo' : 'Activate flow'],
    ]) {
      assert.ok(html.includes(`>${label}<`), label);
      const obsolete = /Configurar meu primeiro aviso|Set up my first notification|Mapear na composição|Map in composition|Settings → Automatic|Configurações → Automático/;
      assert.equal(html.match(obsolete)?.[0], undefined);
    }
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
