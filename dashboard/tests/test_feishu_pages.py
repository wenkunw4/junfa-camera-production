from unittest.mock import Mock
import pytest
from app.config import FeishuConfig
from app.feishu import Feishu

@pytest.mark.parametrize('pages', [
    [{}],
    [{'items': [], 'has_more': True}],
    [{'items': [], 'has_more': True, 'page_token':'same'}, {'items': [], 'has_more':True,'page_token':'same'}],
    [{'items':[{'record_id':'one','fields':{}}], 'total':2, 'has_more':False}],
    [{'items':[{'record_id':'one'}], 'total':1}],
])
def test_incomplete_pages_rejected(pages):
    fs=Feishu(FeishuConfig())
    fs.call=Mock(side_effect=pages)
    with pytest.raises(RuntimeError): list(fs.search_records('base','table'))


def test_explicit_empty_table_and_valid_multiple_pages():
    fs=Feishu(FeishuConfig())
    fs.call=Mock(return_value={'total':0,'has_more':False})
    assert list(fs.search_records('base','table'))==[]
    fs.call=Mock(side_effect=[
        {'items':[{'record_id':'one','fields':{}}],'total':2,'has_more':True,'page_token':'next'},
        {'items':[{'record_id':'two','fields':{}}],'total':2,'has_more':False},
    ])
    assert len(list(fs.search_records('base','table')))==2
