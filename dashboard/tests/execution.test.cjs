const test = require('node:test');
const assert = require('node:assert/strict');
test('execution aggregates counts before computing rates and excludes filtered slots', async () => {
  const {totals} = await import('../management_web/execution.mjs');
  const result = totals([{total:5,covered:2,ok:9,skipped:8,missed:4},
                         {total:3,covered:1,ok:1,analysis:10,capture:2,error:1}]);
  assert.equal(result.ai,'50.0%');
  assert.equal(result.coverage,'37.5%');
  assert.equal(result.finished,23);
  assert.equal(totals([]).ai,'—');
  assert.equal(totals([]).coverage,'—');
});
