const test = require('node:test');
const assert = require('node:assert/strict');
test('execution aggregates counts before computing rates and excludes filtered slots', async () => {
  const {totals} = await import('../management_web/execution.mjs');
  const result = totals([{total:5,covered:2,ok:9,limits:3,skipped:8,missed:4},
                         {total:3,covered:1,ok:1,analysis:10,capture:2,error:1}]);
  assert.equal(result.limits,3);
  assert.equal(result.ai,'50.0%');
  assert.equal(result.coverage,'37.5%');
  assert.equal(result.finished,23);
  assert.equal(totals([]).ai,'—');
  assert.equal(totals([]).coverage,'—');
});

test('deadline rates use summed slots, with no rate while warming up', async () => {
  const {totals} = await import('../management_web/execution.mjs');
  assert.equal(totals([]).compliance,'—');
  assert.equal(totals([{expected:9,punctual:8},{expected:1,punctual:0}]).compliance,'80.0%');
});

test('capture counts use failed rounds across sites, including recovered points', async () => {
  const {failureCounts} = await import('../management_web/execution.mjs');
  assert.deepEqual(failureCounts([{causes:{鉴权失败:2}},{causes:{网络不通:2,鉴权失败:1},ok:1},{}]),
                   [['鉴权失败',3],['网络不通',2]]);
});
