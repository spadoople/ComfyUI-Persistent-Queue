import importlib.util
import pathlib
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
import json

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.modules.setdefault('folder_paths', types.SimpleNamespace(get_user_directory=lambda: tempfile.gettempdir()))

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

database = load('pqueue_test_database', ROOT / 'server' / 'database.py')
hooks = load('pqueue_test_hooks', ROOT / 'server' / 'queue_hook_manager.py')
details = load('pqueue_test_details', ROOT / 'server' / 'job_details.py')


class QueueLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = database.QueueDatabase(str(pathlib.Path(self.tmp.name) / 'queue.sqlite'))

    def tearDown(self):
        self.tmp.cleanup()

    def test_persistence_and_recovery_order(self):
        self.db.record_accepted((8, 'late', {'a': {}}, {'client_id': 'client'}, ['a'], {'secret': 'private'}))
        self.db.record_accepted((2, 'early', {'b': {}}, {'workflow_metadata': {'name': 'test'}}, ['b'], {}))
        jobs = self.db.get_pending_jobs()
        self.assertEqual([j['prompt_id'] for j in jobs], ['early', 'late'])
        self.assertNotIn('private', str(jobs))
        self.db.save_queue_order([(0, 'late'), (1, 'early')])
        self.assertEqual([j['prompt_id'] for j in self.db.get_pending_jobs()], ['late', 'early'])
        self.db.update_job_status('late', 'running')
        self.assertEqual(self.db.mark_stale_running_interrupted(), 1)
        self.assertEqual(self.db.get_job('late')['status'], 'interrupted')
        self.assertEqual([j['prompt_id'] for j in self.db.get_pending_jobs()], ['early'])

    def test_saved_pause_state(self):
        self.assertTrue(self.db.get_setting('paused', True))
        self.db.set_setting('paused', False)
        self.assertFalse(database.QueueDatabase(self.db.db_path).get_setting('paused', True))

    def test_existing_history_survives_schema_upgrade(self):
        old = pathlib.Path(self.tmp.name) / 'old.sqlite'
        conn = sqlite3.connect(old)
        try:
            conn.execute('CREATE TABLE job_history (id INTEGER PRIMARY KEY, prompt_id TEXT, workflow TEXT, outputs TEXT, duration_seconds REAL, created_at TIMESTAMP, completed_at TIMESTAMP, status TEXT)')
            conn.execute("INSERT INTO job_history (id, prompt_id, workflow, status) VALUES (1, 'old-job', '{}', 'success')")
            conn.commit()
        finally:
            conn.close()
        upgraded = database.QueueDatabase(str(old))
        self.assertEqual(upgraded.get_history(1)['prompt_id'], 'old-job')
        self.assertIsNone(upgraded.get_history(1)['details'])

    def test_reference_is_copied_and_original_remains_untouched(self):
        from PIL import Image
        root = pathlib.Path(self.tmp.name)
        source = root / 'reference.png'
        Image.new('RGB', (4, 4), 'red').save(source)
        folder_paths = sys.modules['folder_paths']
        folder_paths.get_input_directory = lambda: str(root)
        folder_paths.get_output_directory = lambda: str(root)
        folder_paths.get_temp_directory = lambda: str(root)
        folder_paths.get_annotated_filepath = lambda name: str(root / name)
        prompt = {'1': {'class_type': 'LoadImage', 'inputs': {'image': 'reference.png'}}}
        graph, info, copies = details.snapshot_references(prompt, 'job')
        self.assertEqual(prompt['1']['inputs']['image'], 'reference.png')
        self.assertTrue(info['references'][0]['preserved'])
        self.assertTrue(info['references'][0]['thumbnail'].startswith('data:image/webp;base64,'))
        self.assertEqual(len(copies), 1)
        Image.new('RGB', (4, 4), 'blue').save(source)
        self.assertEqual(Image.open(root / copies[0]).getpixel((0, 0)), (255, 0, 0))
        self.assertIn('has changed', details.reference_warnings(info, prompt)[0])
        details.remove_snapshots(copies + ['reference.png', '../reference.png'])
        self.assertFalse((root / copies[0]).exists())
        self.assertTrue(source.exists())

    def test_missing_reference_warns_without_changing_graph(self):
        root = pathlib.Path(self.tmp.name)
        sys.modules['folder_paths'].get_input_directory = lambda: str(root)
        sys.modules['folder_paths'].get_annotated_filepath = lambda name: str(root / name)
        prompt = {'1': {'class_type': 'LoadImage', 'inputs': {'image': 'missing.png'}}}
        graph, info, copies = details.snapshot_references(prompt, 'job')
        self.assertEqual(graph, prompt)
        self.assertEqual(copies, [])
        self.assertFalse(info['references'][0]['preserved'])
        self.assertTrue(info['warnings'])

    def test_history_search_and_delete_keep_output_file(self):
        result = pathlib.Path(self.tmp.name) / 'output.png'
        result.write_bytes(b'output')
        self.db.record_accepted((1, 'history-id', {'1': {}}, {}, ['1'], {}))
        self.db.update_job_status('history-id', 'completed')
        history_id = self.db.add_history('history-id', {'1': {}}, {'images': []}, 'success',
                                         details={'references': [{'path': 'portrait.png'}]})
        rows = self.db.list_history_paginated(q='portrait.png')['history']
        self.assertEqual([row['id'] for row in rows], [history_id])
        self.assertTrue(self.db.delete_history(history_id))
        self.assertTrue(result.exists())
        self.assertIsNone(self.db.get_history(history_id))

    def test_rename_does_not_modify_executable_graph(self):
        graph = {'1': {'class_type': 'LoadImage', 'inputs': {'image': 'snapshot.png'}}}
        self.db.record_accepted((1, 'rename-id', graph, {}, ['1'], {}))
        self.assertTrue(self.db.update_job_name('rename-id', 'My workflow'))
        row = self.db.get_job('rename-id')
        self.assertEqual(json.loads(row['workflow']), graph)
        self.assertEqual(row['display_name'], 'My workflow')

    def test_bulk_history_selection_and_deletion(self):
        output = pathlib.Path(self.tmp.name) / 'keep.png'
        output.write_bytes(b'keep')
        first = self.db.add_history('one', {}, {'images': [{'filename': 'keep.png'}]}, 'success', details={'prompts': ['red']})
        second = self.db.add_history('two', {}, {}, 'error', details={'prompts': ['blue']})
        third = self.db.add_history('three', {}, {}, 'success', details={'prompts': ['red']})
        ids = self.db.history_ids(status='success', q='red')
        self.assertEqual(set(ids), {first, third})
        self.assertEqual(self.db.list_history_paginated(status='success', q='red')['total'], len(ids))
        self.assertEqual(self.db.delete_history_many(ids + [first]), 2)
        self.assertIsNotNone(self.db.get_history(second))
        self.assertTrue(output.exists())

    def test_identity_reference_snapshot_respects_linked_override(self):
        from PIL import Image
        root = pathlib.Path(self.tmp.name)
        Image.new('RGB', (4, 4), 'green').save(root / 'source.png')
        sys.modules['folder_paths'].get_input_directory = lambda: str(root)
        module = types.ModuleType('pqueue_fixture_identity')
        module.reference_path = lambda value: root / 'source.png'
        cls = type('Identity', (), {'__module__': module.__name__})
        old_nodes = sys.modules.get('nodes')
        sys.modules[module.__name__] = module
        sys.modules['nodes'] = types.SimpleNamespace(NODE_CLASS_MAPPINGS={'SOSIdentityEditStudio': cls})
        try:
            prompt = {'7': {'class_type': 'SOSIdentityEditStudio', 'inputs': {
                'reference':'library/source.png', 'reference_crop':'0.1,0.1,0.8,0.8',
                'scene_reference':'library/source.png', 'scene_image':['9', 0]}}}
            graph, info, copies = details.snapshot_references(prompt, 'job')
            self.assertTrue(graph['7']['inputs']['reference'].startswith('input/pqueue-snapshot-'))
            self.assertEqual(graph['7']['inputs']['reference_crop'], '0.1,0.1,0.8,0.8')
            self.assertEqual(graph['7']['inputs']['scene_reference'], 'library/source.png')
            self.assertTrue(any('overridden' in warning for warning in info['warnings']))
            details.remove_snapshots(copies)
        finally:
            del sys.modules[module.__name__]
            if old_nodes is None:
                del sys.modules['nodes']
            else:
                sys.modules['nodes'] = old_nodes

    def test_acceptance_hook_and_completion_preserve_current_contract(self):
        class Queue:
            def __init__(self):
                self.mutex = threading.RLock()
                self.currently_running = {}
                self.items = []
            def put(self, item):
                self.items.append(item)
            def get(self, timeout=None):
                item = self.items.pop(0)
                self.currently_running[1] = item
                return item, 1
            def task_done(self, item_id, result, status, process_item=None):
                return process_item(self.currently_running.pop(item_id))

        original_execution = sys.modules.get('execution')
        sys.modules['execution'] = types.SimpleNamespace(PromptQueue=Queue)
        completed = []
        hook = hooks.QueueHookManager(is_paused_fn=lambda: False, on_job_started=lambda _: None,
                                      on_task_done=completed.append, on_job_accepted=self.db.record_accepted)
        try:
            hook.install()
            q = Queue()
            item = (1, 'job', {'1': {'class_type': 'Node'}}, {'extra_pnginfo': {}}, ['1'], {'secret': 'private'})
            self.assertIsNone(self.db.get_job('job'))
            q.put(item)
            self.assertEqual(self.db.get_job('job')['status'], 'pending')
            returned, item_id = q.get()
            self.assertEqual(len(returned), 6)
            self.assertEqual(returned[5], {'secret': 'private'})
            returned[3]['extra_pnginfo']['resolved_prompt'] = 'resolved while running'
            result = q.task_done(item_id, {}, None, process_item=lambda it: it[:5])
            self.assertEqual(len(result), 5)
            self.assertEqual(completed[0][4][3]['extra_pnginfo']['resolved_prompt'], 'resolved while running')
        finally:
            hook.uninstall()
            if original_execution is None:
                del sys.modules['execution']
            else:
                sys.modules['execution'] = original_execution


if __name__ == '__main__':
    unittest.main()
