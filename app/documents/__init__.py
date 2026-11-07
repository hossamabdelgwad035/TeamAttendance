"""Authenticated private document endpoints; never publish a storage URL."""
from flask_babel import gettext, lazy_gettext as _l
import io
from flask import Blueprint, request, session, render_template, redirect, url_for, flash, send_file, abort
from flask_login import current_user
from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired
from wtforms import HiddenField, BooleanField
from wtforms.validators import DataRequired
from app.permissions import roles_required
from app.accounts import validate
from app.attendance.rules import now_utc
from app.leave import load, revision, errors
from . import services
from . import store

documents = Blueprint("documents",__name__,url_prefix="/documents")


@documents.errorhandler(413)
def oversized(error):
    from app.accounts.services import audit
    from sqlalchemy.exc import SQLAlchemyError
    try:
        store.rollback()
        audit(None,"medical_validation_failed",None,None,{"code":"UPLOAD_BODY_TOO_LARGE"},None,"documents")
        store.commit()
    except SQLAlchemyError:
        store.rollback()
    return render_template("error.html",message=gettext('The file or request is too large. The file limit is 10 MB.')),413


class UploadForm(FlaskForm):
    revision = HiddenField(validators=[DataRequired(message=_l('Reload the page.'))])
    certificate = FileField(_l('Medical certificate'),validators=[FileRequired(message=_l('Choose a document.'))])
    confirm = BooleanField(_l('I confirm attaching this document to this request'),validators=[DataRequired(message=_l('Please confirm to continue.'))])


@documents.after_request
def private_headers(response):
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.endpoint == "documents.download":
        response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response.headers["Referrer-Policy"] = (
        "no-referrer" if request.endpoint == "documents.download" else "same-origin")
    return response


@documents.route("/request/<uuid:key>/upload",methods=["GET","POST"])
@roles_required("employee","team_leader")
@errors
def upload(key):
    item = load(key,own=True)
    if item.status != "pending": abort(409)
    form = UploadForm()
    if request.method == "GET": form.revision.data = str(item.revision)
    if request.method == "POST" and (set(request.files) != {"certificate"} or len(request.files.getlist("certificate")) != 1):
        abort(400)
    if validate(form):
        services.upload(current_user.id,session["session_version"],key,revision(form.revision.data),form.certificate.data,now_utc())
        flash(gettext('The file format was validated and saved privately. No antivirus scan was performed.'),"success")
        return redirect(url_for("leave.detail",key=key))
    return render_template("leave/upload.html",form=form,item=item),422 if request.method == "POST" else 200


@documents.get("/<uuid:key>/download")
@roles_required("employee","team_leader","director")
@errors
def download(key):
    data,content_type = services.download(current_user.id,session["session_version"],key,now_utc())
    suffix = {"application/pdf":"pdf","image/jpeg":"jpg","image/png":"png"}[content_type]
    return send_file(io.BytesIO(data),mimetype=content_type,as_attachment=True,
        download_name="medical-certificate."+suffix,conditional=False,etag=False,max_age=0)
