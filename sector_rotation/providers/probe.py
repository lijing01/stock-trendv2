"""Inspect installed API signatures; network probing requires explicit calls."""
import inspect
import importlib.metadata

def probe(source):
    import akshare as ak
    print('AkShare', importlib.metadata.version('akshare'))
    names = ([f'stock_board_{kind}_{suffix}_ths' for kind in ('concept','industry') for suffix in ('name','index')] if source == 'ths' else [f'stock_board_{kind}_{suffix}_em' for kind in ('concept','industry') for suffix in ('name','hist','cons')])
    for name in names:
        func = getattr(ak, name, None)
        print(name, inspect.signature(func) if func else '不可用')
    print('仅检查本地签名；未验证网络响应、字段、单位或稳定 ID。详见 reports/provider_probe.md。')
