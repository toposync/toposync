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
    child=spawn(process.argv[2],["-I","-B","-m","toposync_desktop.server_child",root,"38993"],{env,stdio:["pipe","pipe","inherit"]});
    childExit=once(child,"exit");
    const lines=require("node:readline").createInterface({input:child.stdout});
    let ready=false;
    for await (const line of lines) {
      if(line==="DESKTOP_READY"){ready=true;break;}
    }
    assert(ready);
    browser=await chromium.launch({channel:"chrome"});
    const page=await browser.newPage({baseURL:"http://127.0.0.1:38993"});
    await page.addInitScript(()=>localStorage.setItem("toposync.locale","en"));
    await page.goto("/");
    await page.locator('input[type=password]').first().waitFor();
    assert((await page.request.post("/api/auth/setup",{data:{username:"tester",display_name:"Tester",password}})).ok());
    await page.reload();
    await page.getByRole("button",{name:"Edit",exact:true}).click();
    for(const label of [/^Wall\b/,/^3D model\b/,/^Camera\b/])
      await page.getByRole("button",{name:label}).first().waitFor();
    await checkWorker();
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
