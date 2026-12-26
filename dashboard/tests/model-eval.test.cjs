const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
test("only marked and determinate predictions enter accuracy",async()=>{
  const src=fs.readFileSync(require.resolve("../management_web/model-eval.js"));
  const {metrics}=await import("data:text/javascript;base64,"+src.toString("base64"));
  const row=(expected,...states)=>({expected,result:{ms:5,scenes:states.map(status=>({status}))}});
  const m=metrics([row("正常","正常"),row("正常","正常","违规"),row("违规","正常"),
    row("违规","无法判断"),row("","正常"),{expected:"正常",result:{error:"超时"}}]);
  assert.equal(m.accuracy,"33.3%");
  assert.equal(m.falsePositive,"50.0%");
  assert.equal(m.miss,"100.0%");
  assert.equal(m.unknown,1);
  assert.equal(m.complete,5);
});
