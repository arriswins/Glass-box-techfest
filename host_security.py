"""Private single-workspace hosting. No public live-funds deployment.
The API password is a deployment secret, not an exchange key."""
import base64,hmac,os
from fastapi import Request
from fastapi.responses import JSONResponse,Response

def flag(n):return os.getenv(n,'').strip().lower() in ('1','true','yes')
def hosted():return flag('GLASSBOX_HOSTED')
def password():return os.getenv('GLASSBOX_ACCESS_PASSWORD','')
def live_allowed():
    return flag('GLASSBOX_ALLOW_LIVE_TRADING') and len(password())>=16 and not flag('GLASSBOX_JUDGE_MODE')
def validate_config():
    if (hosted() or flag('GLASSBOX_ALLOW_LIVE_TRADING')) and len(password())<16:
        raise RuntimeError('Set GLASSBOX_ACCESS_PASSWORD to a unique 16+ character password before hosting or enabling live mode.')
    if flag('GLASSBOX_JUDGE_MODE') and flag('GLASSBOX_ALLOW_LIVE_TRADING'):
        raise RuntimeError('Judge deployment cannot enable real funds.')
def authorized(request):
    pw=password()
    if not pw:return not hosted() and not flag('GLASSBOX_ALLOW_LIVE_TRADING')
    try:
        method,data=request.headers.get('authorization','').split(' ',1)
        user,supplied=base64.b64decode(data,validate=True).decode('utf-8').split(':',1)
        return method.lower()=='basic' and hmac.compare_digest(user.encode(),b'glassbox') and hmac.compare_digest(supplied.encode(),pw.encode())
    except (ValueError,UnicodeDecodeError):return False
def install(app):
    validate_config()
    @app.middleware('http')
    async def private_workspace(request:Request,call_next):
        if request.url.path=='/api/health':
            return await call_next(request)
        if not authorized(request):
            return Response('Private GlassBox workspace. Sign in with the deployment password.',status_code=401,headers={'WWW-Authenticate':'Basic realm="GlassBox"','Cache-Control':'no-store'})
        # A cross-site HTML form cannot send this header. No CORS allowances.
        if request.method not in ('GET','HEAD','OPTIONS') and (hosted() or live_allowed() or request.url.path.startswith('/api/exchange/')):
            if request.headers.get('X-GlassBox-Request')!='1':
                return JSONResponse({'detail':'Use the GlassBox browser interface.'},status_code=403)
        response=await call_next(request)
        if request.url.path.startswith('/api/') or request.url.path=='/':
            response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['X-Frame-Options']='DENY'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        return response
