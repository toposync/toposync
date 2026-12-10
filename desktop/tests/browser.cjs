// Run with node and Playwright against the installed private interpreter.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { randomUUID } = require("node:crypto");

async function run() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "toposync-test-"));
  const password = randomUUID();
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith("TOPOSYNC_")));
  const worker = spawn(process.argv[2], ["-I","-B","-c","from toposync.cli import main; main()", "processing-serve","--port","38992","--data-dir",path.join(root,"worker")], {
    env: {...env, TOPOSYNC_PROCESSING_USERNAME:"tester", TOPOSYNC_PROCESSING_PASSWORD:password},
    stdio:"ignore",
  });
  const workerExit = once(worker,"exit");
  async function checkWorker() {
    const url="http://127.0.0.1:38992/api/processing/status";
    const headers={Authorization:"Basic "+Buffer.from("tester:"+password).toString("base64")};
    for(let i=0;i<120;i++){
      assert.equal(worker.exitCode,null);
      const response=await fetch(url,{headers}).catch(()=>null);
      if(response?.ok) return;
      await new Promise(resolve=>setTimeout(resolve,500));
    }
    throw Error("Processing server unavailable");
  }
  let browser,child,childExit;
  try {
    await checkWorker();
    async function start() {
    child=spawn(process.argv[2],["-I","-B","-m","toposync_desktop.server_child",root,"38993"],{env,stdio:["pipe","pipe","inherit"]});
    childExit=once(child,"exit");
    const lines=require("node:readline").createInterface({input:child.stdout});
    let ready=false;
    for await (const line of lines) {
      if(line==="DESKTOP_READY"){ready=true;break;}
    }
    assert(ready);
    }
    await start();
    browser=await chromium.launch({channel:"chrome"});
    const page=await browser.newPage({baseURL:process.argv[3]==="preview" ? "http://localhost:38993":"http://127.0.0.1:38993"});
    await page.addInitScript(()=>localStorage.setItem("toposync.locale","en"));
    await page.goto("/");
    await page.locator('input[type=password]').first().waitFor();
    await page.getByText("Create local account", {exact:true}).waitFor();
    if (process.argv[3] === "preview") await page.getByText("This account gives you access to Toposync Preview on this computer.").waitFor();
    await page.locator("#setupUsername").fill("tester");
    await page.locator("#setupPassword").fill(password);
    await page.locator("#setupConfirm").fill(password + "x");
    await page.getByRole("button", {name:"Create account"}).click();
    assert((await (await page.request.get("/api/auth/status")).json()).requires_setup);
    assert.equal(await page.locator("#setupPassword").inputValue(), password);
    await page.locator("#setupConfirm").fill(password);
    await page.getByRole("button", {name:"Create account"}).click();
    await page.setViewportSize({width:390,height:844});
    await page.getByRole("button", {name:"Add camera",exact:true}).click();
    await page.waitForURL(/settings.*panel=/);
    await page.goBack();
    await page.setViewportSize({width:1280,height:720});
    await page.getByRole("button",{name:"Create my first room",exact:true}).click();
    for(const label of [/^Wall\b/,/^3D model\b/,/^Camera\b/])
      await page.getByRole("button",{name:label}).first().waitFor();
    await checkWorker();

    await page.waitForTimeout(1000); await page.mouse.move(570,300); await page.mouse.down();
    await page.mouse.move(810,480,{steps:12});
    await page.mouse.up(); await page.mouse.click(810,480);
    await page.getByRole("button",{name:"Close",exact:true}).last().click();
    const composition = async () => (await page.request.get("/api/composition")).json();
    let saved;
    for(let i=0;i<50;i++){
      saved=await composition();
      if(saved.elements.filter(e=>e.type.endsWith(".wall")).length===4) break;
      await page.waitForTimeout(100);
    }
    assert.equal(saved.elements.filter(e=>e.type.endsWith(".wall")).length,4);
    await page.getByRole("button",{name:"Back",exact:true}).click();
    await page.locator("canvas").first().waitFor();
    child.stdin.end();
    assert.equal((await childExit)[0],0);
    await start();
    await page.reload();
    await page.getByRole("button",{name:"Edit",exact:true}).waitFor();
    assert.deepEqual((await composition()).elements,saved.elements);
    if(process.env.DESKTOP_SCREENSHOT) {
      await page.waitForTimeout(1000);
      await page.screenshot({path:process.env.DESKTOP_SCREENSHOT});
    }
    child.stdin.end();
    assert.equal((await childExit)[0],0);
    await checkWorker();
    console.log("Authenticated editor and independent processing server passed");
  } finally {
    await browser?.close();
    child?.kill();
    worker.kill();
    await Promise.all([childExit,workerExit]);
    fs.rmSync(root,{recursive:true});
  }
}
run().catch(error=>{ console.error(error);process.exitCode=1; });
