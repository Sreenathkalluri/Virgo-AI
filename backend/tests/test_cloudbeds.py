import io
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from fastapi import HTTPException
from cloudbeds import check_connection


class CloudbedsTests(unittest.TestCase):
    @patch.dict('os.environ', {'CLOUDBEDS_API_TOKEN': 'test-only-token', 'CLOUDBEDS_PROPERTY_ID': '123'}, clear=True)
    @patch('cloudbeds.build_opener')
    def test_safe_response_and_authenticated_get(self, factory):
        response = factory.return_value.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps({'success': True, 'data': {'propertyID': '123', 'propertyName': 'Test hotel', 'privateField': 'omit'}}).encode()
        self.assertEqual(check_connection(), {'status': 'connected', 'provider': 'Cloudbeds', 'property_id': '123', 'property_name': 'Test hotel'})
        request = factory.return_value.open.call_args.args[0]
        self.assertEqual(request.get_method(), 'GET')
        self.assertEqual(request.get_header('Authorization'), 'Bearer test-only-token')
        self.assertIn('propertyID=123', request.full_url)

    @patch.dict('os.environ', {}, clear=True)
    @patch('cloudbeds.build_opener')
    def test_missing_settings_no_request(self, factory):
        with self.assertRaises(HTTPException): check_connection()
        factory.assert_not_called()

    @patch.dict('os.environ', {'CLOUDBEDS_API_TOKEN': 'test', 'CLOUDBEDS_PROPERTY_ID': '123'}, clear=True)
    @patch('cloudbeds.build_opener')
    def test_auth_error_does_not_echo_upstream(self, factory):
        factory.return_value.open.side_effect = HTTPError('https://example.test', 401, 'private-token', {}, io.BytesIO(b'private body'))
        with self.assertRaises(HTTPException) as ctx: check_connection()
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertNotIn('private', ctx.exception.detail)

    @patch.dict('os.environ', {'CLOUDBEDS_API_TOKEN': 'test', 'CLOUDBEDS_PROPERTY_ID': '123'}, clear=True)
    @patch('cloudbeds.build_opener')
    def test_wrong_property_rejected(self, factory):
        factory.return_value.open.return_value.__enter__.return_value.read.return_value = b'{"success":true,"data":{"propertyID":"999","propertyName":"Other hotel"}}'
        with self.assertRaises(HTTPException): check_connection()

    @patch('main.check_connection', create=True)
    def test_route_requires_login(self, unused):
        from fastapi.testclient import TestClient
        from main import app
        with TestClient(app) as client:
            response = client.get('/integrations/cloudbeds/connection')
        self.assertEqual(response.status_code, 401)


class CloudbedsFetchingTests(unittest.TestCase):
    @patch('cloudbeds.fetch_endpoint')
    def test_all_six_and_date_scope(self, fetch):
        from cloudbeds import fetch_all_endpoints
        def fake(endpoint, params=None):
            return {'endpoint': endpoint, 'payload': {'data': [], 'total': 0}, 'request_parameters': params or {}}
        fetch.side_effect = fake
        pages = list(fetch_all_endpoints('2026-10-28', '2026-10-28', '2026-10-30'))
        self.assertEqual(len(pages), 6)
        self.assertEqual(fetch.call_args_list[1].args[1], {'date': '2026-10-28'})
        self.assertEqual(fetch.call_args_list[3].args[1], {'pageNumber': 1, 'pageSize': 50})
        self.assertEqual(fetch.call_args_list[-1].args[1]['endDate'], '2026-10-30')

    @patch('cloudbeds.fetch_endpoint')
    def test_pagination_keeps_fetching_to_total(self, fetch):
        from cloudbeds import fetch_pages
        fetch.side_effect = [{'payload': {'data': [{'reservationID': 'a'}], 'total': 2}}, {'payload': {'data': [{'reservationID': 'b'}], 'total': 2}}]
        self.assertEqual(len(list(fetch_pages('getReservations'))), 2)

    @patch('cloudbeds.fetch_endpoint')
    def test_repeated_page_rejected(self, fetch):
        from cloudbeds import fetch_pages
        fetch.return_value = {'payload': {'data': [{'id': 'a'}], 'total': 3}}
        with self.assertRaises(HTTPException): list(fetch_pages('getReservations'))

    @patch('cloudbeds.fetch_endpoint')
    def test_limit_not_silently_truncated(self, fetch):
        from cloudbeds import fetch_pages
        fetch.return_value = {'payload': {'data': [{'id': 'a'}], 'total': 3}}
        with self.assertRaises(HTTPException): list(fetch_pages('getRooms', max_pages=1))

    @patch.dict('os.environ', {'CLOUDBEDS_API_TOKEN': 'test', 'CLOUDBEDS_PROPERTY_ID': '123'}, clear=True)
    @patch('cloudbeds.build_opener')
    def test_property_cannot_be_overridden(self, factory):
        from cloudbeds import fetch_endpoint
        factory.return_value.open.return_value.__enter__.return_value.read.return_value = b'{"success":true,"data":[]}'
        response = fetch_endpoint('getRooms', {'propertyID': '999', 'propertyIDs': '999'})
        self.assertEqual(response['request_parameters'], {'propertyIDs': '123'})
