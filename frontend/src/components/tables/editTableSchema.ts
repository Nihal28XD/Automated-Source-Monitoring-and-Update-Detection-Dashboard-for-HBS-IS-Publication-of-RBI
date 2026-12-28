import * as z from 'zod';

/** Zod schema for editing an HBS table's configuration. */
export const editSchema = z.object({
  table_name: z.string().min(1, 'Table Name is required'),
  organization: z.string().min(1, 'Organization is required'),
  source_url: z.string().url('Source URL must be valid'),
  monitoring_endpoint_url: z
    .string()
    .url('Monitoring Endpoint must be valid')
    .optional()
    .or(z.literal('')),
  publication_heading: z.string().optional(),
  publication_section: z.string().optional(),
  publication_target: z.string().optional(),
  publication_variant: z.string().optional(),
  publication_keywords: z.string().optional(),
  publication_exclude_keywords: z.string().optional(),
  acquisition_strategy: z.enum(['AUTO', 'API', 'SCRAPER', 'PUBLICATION_LISTING']),
  api_url: z
    .string()
    .transform((val) => val.trim())
    .refine((val) => !val || /^https?:\/\//i.test(val), {
      message: 'API URL must start with http:// or https://',
    })
    .optional()
    .or(z.literal('')),
  api_parameters: z.string().optional(),
  publication_parameters: z.string().optional(),
  target_type: z
    .enum(['AUTO', 'DOCUMENT', 'API', 'DASHBOARD', 'PUBLICATION_LISTING'])
    .optional(),
  publication_date_selector: z.string().optional(),
  publication_date_format: z.string().optional(),
  uploaded_date_selector: z.string().optional(),
  document_link_selector: z.string().optional(),
  identity_strategy: z.string().optional(),
  retention: z.string().optional(),
  artifact_type: z.string().optional(),
  publication_type: z.enum([
    'AUTO',
    'HTML',
    'PDF',
    'EXCEL',
    'Excel',
    'CSV',
    'JSON',
    'PUBLICATION_LISTING',
    'INTERACTIVE_DASHBOARD',
    'DASHBOARD',
  ]),
  frequency: z.enum(['DAILY', 'WEEKLY', 'MONTHLY', 'IRREGULAR']),
  expected_release_month: z.coerce.number().min(0).max(12).optional(),
  expected_release_day: z.coerce.number().min(0).max(31).optional(),
  preferred_language: z.string().default('English').optional(),
  language_handling: z.string().default('AUTO').optional(),
  active: z.boolean().default(true),
});

export type EditFormValues = z.infer<typeof editSchema>;
