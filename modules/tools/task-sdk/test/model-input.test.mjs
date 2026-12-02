import test from 'node:test';
import assert from 'node:assert/strict';
import { HostBridge, encode, MAX_FRAME_BYTES } from '../protocol.mjs';
const task_id = 'tsk_00000000-0000-4000-8000-000000000001';
const transport = { version: 1, max_request_bytes: 1048576, chunk_bytes: 32768 };

test('v4 quota refusal emits no staging, commit, or model operation', async () => {
  const frames=[];
  const bridge=new HostBridge({task_id,harness:{model_input_transport:transport}}, value=>frames.push(value));
  await assert.rejects(bridge.responses({input:'x'.repeat(1048576)}), /quota/);
  assert.deepEqual(frames,[]);
});

test('old grants retain one-frame input bound', async () => {
  const bridge=new HostBridge({task_id}, value=>encode(value));
  await assert.rejects(bridge.responses({input:'x'.repeat(MAX_FRAME_BYTES)}), /frame exceeds/);
});

test('cancellation during staging cannot send model commit', async () => {
  const frames=[];
  let bridge;
  bridge=new HostBridge({task_id,harness:{model_input_transport:transport}}, value=>{
    frames.push(value);
    assert.ok(encode(value).length<=MAX_FRAME_BYTES);
    if(value.type==='model.input.chunk') bridge.controller.abort();
  });
  await assert.rejects(bridge.responses({input:'x'.repeat(139067)}));
  assert.equal(frames.length,1);
  assert.equal(frames[0].type,'model.input.chunk');
});
