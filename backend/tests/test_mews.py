import json
import io
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from mews import MewsClient, MewsError


class MewsTests(unittest.TestCase):
    def client(self):
        return MewsClient('https://api.mews-demo.com','private-client','private-access')

    @patch('mews.build_opener')
    def test_credentials_go_to_post_body_but_not_stored_parameters(self,opener):
        opener.return_value.open.return_value.__enter__.return_value.read.return_value=b'{"Services":[],"Cursor":null}'
        page=self.client().fetch('services/getAll',{'Limitation':{'Count':100}})
        request=opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_method(),'POST')
        self.assertEqual(json.loads(request.data)['AccessToken'],'private-access')
        self.assertNotIn('private',str(page))
        self.assertNotIn('Authorization',request.headers)

    def test_untrusted_host_and_credential_override_rejected(self):
        with self.assertRaises(MewsError):
            MewsClient('https://example.com','a','b')
        with self.assertRaises(MewsError):
            self.client().fetch('services/getAll',{'AccessToken':'override'})

    def test_pagination_follows_cursor_until_null(self):
        client=self.client()
        client.fetch=MagicMock(side_effect=[
            {'payload':{'Services':[{'Id':'one'}],'Cursor':'next'}},
            {'payload':{'Services':[],'Cursor':None}}])
        self.assertEqual(len(list(client.pages('services/getAll'))),2)
        self.assertEqual(client.fetch.call_args.args[1]['Limitation']['Cursor'],'next')

    def test_repeated_cursor_and_page_limit_fail(self):
        client=self.client()
        client.fetch=MagicMock(return_value={'payload':{'Services':[{'Id':'one'}],'Cursor':'same'}})
        with self.assertRaises(MewsError): list(client.pages('services/getAll'))
        with self.assertRaises(MewsError): list(client.pages('services/getAll',max_pages=1))

    @patch('mews.build_opener')
    def test_upstream_errors_never_echo_secret_body(self,opener):
        opener.return_value.open.side_effect=HTTPError('https://api.mews-demo.com',401,'private-access',{},io.BytesIO(b'private-access'))
        with self.assertRaises(MewsError) as error:
            self.client().fetch('configuration/get')
        self.assertEqual(str(error.exception),'http_401')
        self.assertNotIn('private',str(error.exception))
