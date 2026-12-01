const {test}=require('node:test');
const assert=require('node:assert/strict');
const {escapeHTML,csvCell}=require('../management_web/admin.js');
test('escape remote table values',()=>assert.equal(escapeHTML('<img src="x">'), '&lt;img src=&quot;x&quot;&gt;'));
test('CSV stops spreadsheet formulas and preserves quoted cells',()=>{
  assert.equal(csvCell(' =HYPERLINK("x")'), '"\' =HYPERLINK(""x"")"');
  assert.equal(csvCell('a,b'), '"a,b"');
  assert.equal(csvCell(null), '""');
});
