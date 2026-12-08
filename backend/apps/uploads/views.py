from uuid import UUID

from django.http import HttpResponse, HttpResponseRedirect
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.exceptions import BadRequest, Forbidden
from apps.core.media import MediaSignatureError, verify_signed_media
from apps.identity.permissions import IsAdminUser, IsBrandOrCreator, IsCreator
from apps.uploads import services, storage
from apps.uploads.models import Upload, UploadStatus
from apps.uploads.serializers import DownloadUrlOutput, UploadCreatedOutput, UploadCreateInput, UploadOutput


class UploadCreateView(APIView):
    """Step 1: get a single-use URL. Step 2: PUT the file there. Step 3: call /complete/."""

    permission_classes = [IsBrandOrCreator]
    throttle_scope = "writes"

    @extend_schema(request=UploadCreateInput, responses={201: UploadCreatedOutput})
    def post(self, request: Request) -> Response:
        data = UploadCreateInput(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        upload, url = services.create_upload(
            user=request.user,
            kind=v["kind"],
            content_type=v["contentType"],
            size=v["size"],
            original_filename=v.get("originalFilename", ""),
        )
        return Response(
            {
                "upload": UploadOutput(upload).data,
                "uploadUrl": url,
                "method": "PUT",
                "headers": {"Content-Type": upload.declared_content_type},
            },
            status=status.HTTP_201_CREATED,
        )


class UploadCompleteView(APIView):
    permission_classes = [IsBrandOrCreator]
    throttle_scope = "writes"

    @extend_schema(request=None, responses=UploadOutput)
    def post(self, request: Request, upload_id: UUID) -> Response:
        return Response(UploadOutput(services.complete_upload(user=request.user, upload_id=upload_id)).data)


class UploadDownloadUrlView(APIView):
    permission_classes = [IsBrandOrCreator | IsAdminUser]

    @extend_schema(responses=DownloadUrlOutput)
    def get(self, request: Request, upload_id: UUID) -> Response:
        return Response(services.download_url(user=request.user, upload_id=upload_id))


class GalleryItemView(APIView):
    permission_classes = [IsCreator]

    @extend_schema(responses={204: None})
    def delete(self, request: Request, media_id: UUID) -> Response:
        services.delete_gallery_item(user=request.user, media_id=media_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignedMediaView(APIView):
    """Validate HMAC signature + expiration timestamp and redirect to a short-lived file URL."""

    authentication_classes: list = []
    permission_classes = [AllowAny]

    @extend_schema(responses={302: None})
    def get(self, request: Request) -> HttpResponse:
        try:
            target, remaining = verify_signed_media(
                encoded_target=request.query_params.get("u", ""),
                exp_raw=request.query_params.get("exp", ""),
                sig=request.query_params.get("sig", ""),
            )
        except MediaSignatureError as exc:
            if exc.status_code == 400:
                raise BadRequest(exc.message, code=exc.code) from None
            raise Forbidden(exc.message, code=exc.code) from None

        redirect_url = target
        upload = (
            Upload.objects.filter(public_url=target, status=UploadStatus.READY)
            .only("bucket", "storage_key")
            .first()
        )
        if upload and upload.bucket and upload.storage_key:
            try:
                redirect_url = storage.signed_download_url(upload.bucket, upload.storage_key, remaining)
            except storage.StorageError:
                redirect_url = target

        resp = HttpResponseRedirect(redirect_url)
        resp["Cache-Control"] = "private, no-store"
        return resp
