import ast,sys
src=open('main.py','r',encoding='utf-8').read()
try:
    ast.parse(src)
    print('OK')
except SyntaxError as e:
    print('SyntaxError:', e)
