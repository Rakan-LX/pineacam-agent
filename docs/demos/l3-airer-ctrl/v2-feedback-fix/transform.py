def transform(data):
    cmd = data.get('command', '').strip().lower()
    if cmd in ('开灯','打开灯','晾衣架开灯','开灯 ','灯开'):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': True, 'speech': '晾衣架灯已打开'}
    if cmd in ('关灯','关闭灯','晾衣架关灯','关灯 ','灯关'):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 3, 'piid': 1, 'value': False, 'speech': '晾衣架灯已关闭'}
    if cmd in ('上升','上升晾衣架','晾衣架上升','上升 '):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 1, 'speech': '晾衣架正在上升'}
    if cmd in ('下降','下降晾衣架','晾衣架下降','下降 '):
        return {'ok': True, 'op': 'set_prop', 'device': 'airer', 'siid': 2, 'piid': 5, 'value': 2, 'speech': '晾衣架正在下降'}
    return {'ok': False, 'speech': '不支持的指令，请说开灯、关灯、上升或下降'}