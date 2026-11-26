"""A cell controller binding requires both live identities and exact routing CAS."""

import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock


class ControllerBindingTests(unittest.TestCase):
    def setUp(self):
        from devlake_poc.test_s02_cell_registry import CellRegistryTest
        CellRegistryTest.setUp(self)
        path = Path(__file__).resolve().parents[1] / 'scripts/bind_continuous_controller.py'
        spec = importlib.util.spec_from_file_location('controller_binding', path)
        self.binding = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.binding)
        self.current = {key: self.config[key] for key in ('tenant_id', 'project_id', 'cell_id', 'realm_id',
            'realm_revision', 'database_ref', 'role_ref', 'object_prefix', 'consumer', 'audience')}
        self.current.update(state='active', routing_revision=4)
        self.controller = 'registered-controller'
        self.role = 'arn:aws:iam::000000000000:role/registered-controller'

    def test_foreign_role_and_stale_routing_cannot_mutate_cell(self):
        read, worker = mock.Mock(), mock.Mock()
        for controller, role, revision in [
            (self.controller, self.role.replace('000000000000', '111111111111'), 4),
            (self.config['consumer'], self.role, 4), ("controller'", self.role, 4),
            (self.controller, self.role, True),
        ]:
            with self.subTest(controller=controller, role=role, revision=revision), self.assertRaises(ValueError):
                self.binding.bind(self.config, controller, role, revision, read=read, worker=worker)
        read.assert_not_called()
        worker.assert_not_called()
        read.side_effect = ['3', json.dumps({**self.current, 'routing_revision': 5})]
        with self.assertRaisesRegex(ValueError, 'routing revision'):
            self.binding.bind(self.config, self.controller, self.role, 4, read=read, worker=worker)
        self.assertEqual(read.call_count, 2)
        self.assertEqual([call.args[0]['consumer'] for call in worker.call_args_list], [self.config['consumer'], self.controller])

    def test_compare_and_set_preserves_collector_and_rechecks_registrations(self):
        receipt = {'cell_id': self.config['cell_id'], 'controller_id': self.controller,
                   'collector_id': self.config['consumer'], 'routing_revision': 5}
        read = mock.Mock(side_effect=['3', json.dumps(self.current), json.dumps(receipt)])
        worker = mock.Mock()
        result = self.binding.bind(self.config, self.controller, self.role, 4, read=read, worker=worker)
        self.assertEqual(result, receipt)
        statement = read.call_args.args[1]
        self.assertIn('cell.routing_revision = 4', statement)
        self.assertIn("cell.workload_id = :'consumer'", statement)
        self.assertIn("binding.product_id = :'product_id'", statement)
        self.assertIn("realm.state = 'active'", statement)
        self.assertNotIn('SET workload_id', statement)
        self.assertEqual(worker.call_count, 4)
