"""Consistent units without inferring packaging from item names."""
import re


UNIT_ALIASES = {
    'person': 'Person', 'persons': 'Person', 'people': 'Person', 'personnel': 'Person',
    'pcss': 'Piece', 'piece(s)': 'Piece',
    'boxs': 'Box', 'ltr': 'Litre', 'ltrs': 'Litre', 'dzn': 'Dozen',
    'pack': 'Pack', 'packs': 'Pack', 'bar': 'Bar', 'bars': 'Bar',
    'tray': 'Tray', 'trays': 'Tray', 'sheet': 'Sheet', 'sheets': 'Sheet',
    'bucket': 'Bucket', 'buckets': 'Bucket', 'head': 'Head', 'heads': 'Head',
    'heap': 'Heap', 'heaps': 'Heap', 'metre': 'Metre', 'metres': 'Metre',
    'jerrycan': 'Jerrycan', 'jerrycans': 'Jerrycan',
    'cartridge': 'Cartridge', 'cartridges': 'Cartridge', 'catridges': 'Cartridge',
    'copy': 'Copy', 'copies': 'Copy', 'loaf': 'Loaf', 'loaves': 'Loaf',
    'sachet': 'Sachet', 'sachets': 'Sachet', 'sackets': 'Sachet',
    'pc': 'Piece', 'pcs': 'Piece', 'piece': 'Piece', 'pieces': 'Piece',
    'each piece': 'Piece', 'each': 'Each', 'unit': 'Each',
    'kg': 'kg', 'kgs': 'kg', 'kilogram': 'kg', 'kilograms': 'kg',
    'liters': 'Litre', 'litres': 'Litre', 'liter': 'Litre', 'litre': 'Litre',
    'l': 'Litre', 'pkt': 'Packet', 'pkts': 'Packet', 'packet': 'Packet', 'packets': 'Packet',
    'box': 'Box', 'boxes': 'Box', 'ream': 'Ream', 'reams': 'Ream',
    'roll': 'Roll', 'rolls': 'Roll', 'bottle': 'Bottle', 'bottles': 'Bottle',
    'tin': 'Tin', 'tins': 'Tin', 'pair': 'Pair', 'pairs': 'Pair',
    'set': 'Set', 'sets': 'Set', 'each set': 'Set', 'dozen': 'Dozen', 'dozens': 'Dozen',
    'ctn': 'Carton', 'ctns': 'Carton', 'carton': 'Carton', 'cartons': 'Carton',
    'bundle': 'Bundle', 'bundles': 'Bundle', 'sack': 'Sack', 'sacks': 'Sack',
    'bunch': 'Bunch', 'bunches': 'Bunch', 'can': 'Can', 'cans': 'Can',
    'book': 'Book', 'books': 'Book', 'day': 'Day', 'days': 'Day',
    'hour': 'Hour', 'hours': 'Hour', 'month': 'Month', 'months': 'Month',
    'session': 'Session', 'sessions': 'Session', 'event': 'Event', 'events': 'Event',
}


def normalize_unit(value):
    value = re.sub(r'\s+', ' ', str(value or '')).strip()
    return UNIT_ALIASES.get(value.casefold().rstrip('.'), value)


def recognized_unit(value):
    """For headerless columns, accept known units rather than justification text."""
    value = re.sub(r'\s+', ' ', str(value or '')).strip()
    return normalize_unit(value) if value.casefold().rstrip('.') in UNIT_ALIASES else ''
