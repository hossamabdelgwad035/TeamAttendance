"""Production headers/errors and fake-fetcher smoke checks; never open sockets."""
from unittest.mock import MagicMock
import ssl

import pytest
from flask import abort, make_response
from sqlalchemy.exc import OperationalError
from werkzeug.exceptions import MethodNotAllowed

from test_production_hardening import factory
from scripts import post_deploy_check as smoke


@pytest.mark.parametrize("mode", ["production","prod","development","testing"])
@pytest.mark.parametrize("secure", [False,True])
def test_security_headers_and_hsts(factory,mode,secure):
    app = factory(APP_ENV=mode)
    response = app.test_client().get('/health',base_url=('https' if secure else 'http')+'://team.example.invalid')
    assert response.headers['X-Content-Type-Options']=='nosniff'
    assert response.headers['X-Frame-Options']=='DENY'
    assert response.headers['Permissions-Policy']=='geolocation=(self), camera=(), microphone=()'
    assert ('Strict-Transport-Security' in response.headers)==(secure and mode not in {'development','testing'})
    if 'Strict-Transport-Security' in response.headers:
        assert response.headers['Strict-Transport-Security']=='max-age=15552000'
    assert 'Content-Security-Policy' not in response.headers


@pytest.mark.parametrize('hops',[0,1])
def test_hsts_requires_explicitly_trusted_proxy(factory,hops):
    app=factory(APP_ENV='production',TRUSTED_PROXY_HOPS=hops)
    response=app.test_client().get('/health',headers={'X-Forwarded-Proto':'https'})
    assert ('Strict-Transport-Security' in response.headers)==bool(hops)


def test_route_security_headers_not_overridden(factory):
    app=factory(APP_ENV='production')
    @app.get('/private-check')
    def private():
        response=make_response('synthetic')
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Content-Security-Policy']="default-src 'none'; sandbox"
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['X-Frame-Options']='SAMEORIGIN'
        return response
    response=app.test_client().get('/private-check',base_url='https://team.example.invalid')
    assert response.headers['Referrer-Policy']=='no-referrer'
    assert response.headers['Content-Security-Policy']=="default-src 'none'; sandbox"
    assert response.headers['X-Frame-Options']=='SAMEORIGIN'


@pytest.mark.parametrize('locale',['ar','en'])
@pytest.mark.parametrize('code',[400,403,404,405,429,500])
def test_generic_bilingual_http_errors_hide_descriptions(factory,code,locale):
    app=factory(APP_ENV='production',DEBUG=False,PROPAGATE_EXCEPTIONS=False)
    @app.get('/error-check')
    def failure():
        if code==405:raise MethodNotAllowed(valid_methods=['GET'],description='PRIVATE-SQL-PATH')
        abort(code,description='PRIVATE-SQL-PATH')
    client=app.test_client();client.set_cookie('teamattendance_language',locale)
    response=client.get('/error-check',base_url='https://localhost')
    assert response.status_code==code
    assert f'lang="{locale}"' in response.text and 'role="alert"' in response.text
    assert 'PRIVATE-SQL-PATH' not in response.text and 'Traceback' not in response.text
    assert not app.debug
    if code==405:assert response.headers['Allow']=='GET'


def test_unhandled_exception_and_database_error_have_sanitized_output_and_logs(factory,caplog):
    app=factory(APP_ENV='production',PROPAGATE_EXCEPTIONS=False)
    @app.get('/crash-check')
    def crash():
        raise ValueError('PRIVATE-PASSWORD SELECT SQL /private/server/path')
    @app.get('/database-error-check')
    def database_error():
        raise OperationalError('PRIVATE-SQL',{'password':'PRIVATE-PASSWORD'},Exception('PRIVATE-PATH'))
    client=app.test_client()
    for path,code in (('/crash-check',500),('/database-error-check',503)):
        response=client.get(path)
        assert response.status_code==code and 'role="alert"' in response.text
        assert 'PRIVATE' not in response.text+caplog.text and 'Traceback' not in response.text+caplog.text
    assert 'request_failed exception_class=ValueError' in caplog.text
    assert all(not record.exc_info for record in caplog.records)


def test_production_database_logging_defaults_do_not_expose_parameters(monkeypatch):
    import config
    monkeypatch.setattr(config,'load_dotenv',lambda *a,**k:None)
    monkeypatch.setenv('DATABASE_URL','postgresql://synthetic.invalid/synthetic')
    monkeypatch.setenv('SECRET_KEY','offline-config-key')
    monkeypatch.setenv('APP_ENV','production')
    settings=config.environment_config()
    assert settings['DEBUG'] is False
    assert settings['SQLALCHEMY_ENGINE_OPTIONS']['hide_parameters'] is True
    assert settings['SQLALCHEMY_ENGINE_OPTIONS']['echo'] is False


def fake_fetcher(url):
    headers=[(name,value) for name,value in smoke.SECURITY_HEADERS.items()]
    if url.startswith('http:'):
        return smoke.Response(301,[('Location','https://team.example.invalid/')],b'',.01)
    if url.endswith('/health'):
        return smoke.Response(200,headers,b'{"status":"ok"}',.01,True)
    return smoke.Response(200,headers+[('Set-Cookie','session=synthetic; Secure; HttpOnly; SameSite=Lax')],
                          b'<input type="hidden" name="csrf_token" value="synthetic">',.01,True)


def test_smoke_all_checks_with_fake_fetcher(capsys):
    seen=[]
    def fetch(url):seen.append(url);return fake_fetcher(url)
    assert smoke.main(['https://team.example.invalid','--check-http-redirect'],fetcher=fetch)==0
    output=capsys.readouterr().out
    assert 'FAIL' not in output and 'WebSocket' in output and 'GPS' in output
    assert len(seen)==3 and 'synthetic' not in output


def test_smoke_transport_uses_default_tls_and_no_credentials_or_cookies(monkeypatch):
    from email.message import Message
    response=MagicMock()
    response.code=200;response.headers=Message();response.read.return_value=b'{"status":"ok"}'
    opener=MagicMock();opener.open.return_value=response
    handlers=[]
    monkeypatch.setattr(smoke,'build_opener',lambda *args:(handlers.extend(args),opener)[1])
    result=smoke.fetch('https://team.example.invalid/health')
    request=opener.open.call_args.args[0]
    assert not request.has_header('Authorization') and not request.has_header('Cookie')
    assert opener.open.call_args.kwargs['timeout']==5
    context=next(h._context for h in handlers if isinstance(h,smoke.HTTPSHandler))
    assert context.check_hostname and context.verify_mode==ssl.CERT_REQUIRED
    assert any(isinstance(h,smoke.NoRedirect) for h in handlers)
    assert result.tls_verified


@pytest.mark.parametrize('problem',['cookie','csrf','status','slow','header','tls','redirect'])
def test_smoke_failure_is_nonzero_without_response_data(problem,capsys):
    def fetch(url):
        response=fake_fetcher(url)
        if problem=='cookie':response.headers=[(k,v) for k,v in response.headers if k!='Set-Cookie']
        if problem=='csrf' and url.endswith('/auth/login'):response.body=b'PRIVATE-BODY'
        if problem=='status':response.status=503
        if problem=='slow':response.elapsed=6
        if problem=='header':response.headers=[]
        if problem=='tls':raise ssl.SSLCertVerificationError('PRIVATE-ERROR')
        if problem=='redirect' and url.startswith('http:'):response.headers=[('Location','https://evil.invalid/')]
        return response
    assert smoke.main(['https://team.example.invalid','--check-http-redirect'],fetcher=fetch)==1
    output=capsys.readouterr().out
    assert 'FAIL' in output and 'PRIVATE' not in output


@pytest.mark.parametrize('target',['http://team.example.invalid','https://user:password@team.example.invalid',
    'https://team.example.invalid?token=private','https://team.example.invalid#private'])
def test_smoke_rejects_unsafe_targets_before_fetch(target,capsys):
    assert smoke.main([target],fetcher=lambda url:pytest.fail('must not fetch'))==2
    assert 'password' not in capsys.readouterr().out



def test_sanitized_log_has_only_deepest_application_frame_metadata(factory,caplog):
    app=factory(APP_ENV='production',PROPAGATE_EXCEPTIONS=False)
    namespace={'__name__':'app.sanitized_probe'}
    exec(compile("def deepest():\n    private_value = 'PRIVATE-TOKEN'\n    raise ValueError(private_value)\ndef middle():\n    deepest()\n", '/PRIVATE-SERVER-PATH/probe.py','exec'),namespace)
    @app.get('/source-probe')
    def source_probe():return namespace['middle']()
    response=app.test_client().get('/source-probe')
    assert response.status_code==500
    assert 'module=app.sanitized_probe function=deepest line=3' in caplog.text
    assert 'exception_class=ValueError' in caplog.text
    assert 'PRIVATE' not in caplog.text+response.text
    assert all(not record.exc_info for record in caplog.records)
