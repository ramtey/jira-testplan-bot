import { partnerDocumentFilename } from '../utils/filename-sanitizer';
import { UploadJob, jobRepository } from '../repositories/base-job-repository';
import { partnerClient } from '../clients/partner-client';
import { logger } from '../logger';

export async function processJob(job: UploadJob): Promise<void> {
  try {
    const url = job.s3Key ? await getPresignedUrl(job.s3Key) : job.documentUrl;
    const uploadPayload = { url, fileName: partnerDocumentFilename(job.fileName) };
    const result = await partnerClient.uploadDocument(job.listingId, uploadPayload);
    await jobRepository.markCompleted(job.id, result.documentId);
  } catch (err) {
    logger.error({ err, jobId: job.id, fileName: job.fileName }, 'Error processing document upload job');
    await jobRepository.markFailed(job.id, err);
  }
}

declare function getPresignedUrl(key: string): Promise<string>;
